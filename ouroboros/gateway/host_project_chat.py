"""Owner-bound connector input to existing project rooms; no external resource policy.

A reviewed inject_chat transport is already an owner door. This adapter derives
its target from a canonical project and checks parent-Place owner identity rather
than accepting a connector's chat_id or an owner flag. Non-owner public readers
remain readers; they are not promoted to owner by the conversation's location.
"""
from __future__ import annotations

from starlette.responses import JSONResponse

from ouroboros import projects_registry as registry
from ouroboros.project_admission import project_incarnation
from ouroboros.project_management import conversation_name
from ouroboros.store import StoreError


class ProjectChatUnavailable(RuntimeError):
    """The host could not establish a routing or output fact; this is not denial."""


class ProjectPermissionError(ValueError):
    """Parent Place or owner-confirmation check failed."""


def _parent_place(root, *, skill, provider, account_id, parent_id):
    from ouroboros.places import resolve_place

    try:
        return resolve_place(root, connector=skill, provider=provider,
            account_id=account_id, conversation_id=parent_id, thread_id='')
    except (OSError, ValueError, StoreError) as exc:
        raise ProjectChatUnavailable('Could not establish the parent Place') from exc


def project_view(root, project_id):
    if registry.sanitize_project_id(project_id) != project_id:
        raise ValueError('Project id must be canonical')
    try:
        row = registry.get_reserved_project(root, project_id, strict=True)
    except (OSError, ValueError, StoreError) as exc:
        raise ProjectChatUnavailable('Could not read the Projects registry') from exc
    if row is None:
        raise ValueError('Unknown project')
    return {key: row[key] for key in ('id', 'chat_id', 'lifecycle')} | {
        'routing_incarnation': project_incarnation(row),
        'external_conversation_name': conversation_name(row),
        'route_to_discord': row.get('route_to_discord') is True}


def admit_project_input(root, skill, body):
    from ouroboros.places import is_owner_account
    expected = {'project_id', 'incarnation', 'provider', 'account_id', 'parent_id',
                'conversation_id', 'actor', 'source_event_id', 'text'}
    allowed = expected | {'attachments'}
    if not isinstance(body, dict) or not expected.issubset(body) or (set(body) - allowed):
        raise ValueError('Expected project, incarnation and exact provider event facts')
    has_attachments = isinstance(body.get('attachments'), list) and len(body['attachments']) > 0
    if 'attachments' in body and not isinstance(body['attachments'], list):
        raise ValueError('attachments must be a list')
    required_nonempty = expected - {'actor', 'text'} if has_attachments else expected - {'actor'}
    if not isinstance(body['text'], str) or any(not isinstance(body[key], str) or not body[key] for key in required_nonempty):
        raise ValueError('Provider event fields must be nonempty strings')
    actor = body['actor']
    if (not isinstance(actor, dict) or actor.get('authenticated') is not True
            or actor.get('is_bot') is not False or not isinstance(actor.get('id'), str)):
        raise ValueError('An authenticated human owner event is required')
    place = _parent_place(root, skill=skill, provider=body['provider'],
        account_id=body['account_id'], parent_id=body['parent_id'])
    if place is None or place.state != 'active' or not is_owner_account(place, actor['id'], body['account_id']):
        raise ProjectPermissionError('Parent Place must be Active and this actor owner-confirmed')
    project = project_view(root, body['project_id'])
    if project['lifecycle'] != 'active' or project['routing_incarnation'] != body['incarnation']:
        raise ValueError('Project is closed or its incarnation changed')
    # The source event and external address stay by value. Labels never select a room.
    return dict(chat_id=project['chat_id'], user_id=int(actor['id']), text=body['text'],
        expected_project={'id': project['id'], 'incarnation': project['routing_incarnation']},
        sender_label=str(actor.get('display_name') or actor['id']),
        client_message_id=f"{body['provider']}:{body['account_id']}:{body['source_event_id']}",
        transport={'skill': skill, 'provider': body['provider'], 'account_id': body['account_id'],
                   'conversation_id': body['conversation_id'], 'parent_id': body['parent_id'],
                   'project_id': project['id'], 'project_incarnation': project['routing_incarnation']},
        **({'attachments': body['attachments']} if has_attachments else {}))


def project_output(root, project_id, query, *, skill):
    """One indexed page of externally addressed canonical output, never latest-answer guessing.

    Follow the existing host Reply reference to the immutable owner ingress, not
    the live chat binding or an absent out-row transport. A turn retains its
    original destination when later inputs steer it. Uncorrelated speech stays
    local; a missing/unreadable origin withholds the page rather than losing it.
    """
    from ouroboros import dialogue_store
    project = project_view(root, project_id)
    if any(not query.get(key) for key in ('provider', 'account_id', 'parent_id', 'conversation_id', 'incarnation')):
        raise ValueError('Exact external destination and incarnation are required')
    after = int(query.get('after', '-1'))
    if after < -1:
        raise ValueError('after must be a canonical position or -1 before the first row')
    with dialogue_store.transaction(root, write=False) as conn:
        rows = list(conn.execute("SELECT seq,body FROM dialogue WHERE stream='chat' AND chat_id=? AND seq>? ORDER BY seq LIMIT 100",
                                 (project['chat_id'], after)))
    from ouroboros.chat_chain import resolve_row
    outputs, origins = [], {}
    for row in rows:
        value = dialogue_store.decode(row['body'])
        if (value.get('direction') != 'out' or value.get('is_progress')
                or value.get('type')):
            continue
        address = (value.get('reply_to') or {}).get('address')
        if not address:
            continue
        if address not in origins:
            origin, resolution = resolve_row(root, address)
            if origin is None:
                raise ProjectChatUnavailable('Reply origin is unavailable: ' + resolution['status'])
            origins[address] = origin
        origin = origins[address]
        transport = origin.get('transport') or {}
        if (origin.get('direction') == 'in' and origin.get('chat_id') == project['chat_id']
                and origin.get('source') == f'skill:{skill}'
                and transport.get('skill') == skill and transport.get('project_id') == project_id
                and all(transport.get(key) == query.get(key) for key in ('provider', 'account_id', 'parent_id', 'conversation_id'))
                and transport.get('project_incarnation') == query.get('incarnation')):
            outputs.append({'id': str(row['seq']), 'text': value.get('text', '')})
    return {'outputs': outputs, 'after': rows[-1]['seq'] if rows else after}


async def project_lookup(request):
    from ouroboros.gateway import host_service as host
    ctx = request.app.state.host_service_context
    try:
        skill, token = await host._authenticated(ctx, request.headers.get('x-skill-token', ''), 'inject_chat')
        await host._bounded_host_read(ctx, lambda: ctx.require_permission(skill, token, 'presence'))
        project_id = request.path_params['project_id']
        if not ctx.rate_limiter.allow(f'{skill}:project_lookup:{project_id}'):
            return JSONResponse({'ok': False, 'error': 'rate limit exceeded'}, status_code=429)
        if request.query_params.get('output') == '1':
            def read_output():
                query = request.query_params
                place = _parent_place(ctx.data_dir, skill=skill, provider=query.get('provider', ''),
                    account_id=query.get('account_id', ''), parent_id=query.get('parent_id', ''))
                if place is None or place.state != 'active':
                    raise ProjectPermissionError('Parent Place must be Active for output reading')
                return project_output(ctx.data_dir, request.path_params['project_id'], query, skill=skill)
            body = await host._bounded_host_read(ctx, read_output)
            return JSONResponse(body)
        body = await host._bounded_host_read(ctx, lambda: project_view(ctx.data_dir, request.path_params['project_id']))
        return JSONResponse({'project': body})
    except (ProjectChatUnavailable, StoreError) as error:
        return JSONResponse({'ok': False, 'error': str(error)}, status_code=503)
    except (ProjectPermissionError, host.HostServiceAuthError) as error:
        return JSONResponse({'ok': False, 'error': str(error)}, status_code=403)
    except ValueError as error:
        return JSONResponse({'ok': False, 'error': str(error)}, status_code=400)


async def project_input(request):
    from ouroboros.gateway import host_service as host
    ctx = request.app.state.host_service_context
    try:
        skill, token = await host._authenticated(ctx, request.headers.get('x-skill-token', ''), 'inject_chat')
        await host._bounded_host_read(ctx, lambda: ctx.require_permission(skill, token, 'presence'))
        raw = await request.json()
        payload = await host._bounded_host_read(ctx, lambda: admit_project_input(ctx.data_dir, skill, raw))
    except (ProjectChatUnavailable, StoreError) as error:
        return JSONResponse({'ok': False, 'error': str(error)}, status_code=503)
    except (ProjectPermissionError, host.HostServiceAuthError) as error:
        return JSONResponse({'ok': False, 'error': str(error)}, status_code=403)
    except ValueError as error:
        return JSONResponse({'ok': False, 'error': str(error)}, status_code=400)
    return await host._api_chat_inject(request, admitted_payload=payload)
