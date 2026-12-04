"""A configured keyed route lacked a readable key; no provider request was dispatched."""

from typing import Any, Mapping

from ouroboros.llm_attempt import PROVIDER_POLICY_REFUSAL, ConnectionUnavailable, ProviderPolicyRefusal
from ouroboros.transport_custody import ProviderNotDispatched


class CredentialMissing(ConnectionUnavailable, ProviderNotDispatched):
    """A permanent pre-send failure, not a provider reply or a connection-choice wait."""

    route_withheld = True

    def __init__(self, provider: str, connection: str = "", model: str = "") -> None:
        from ouroboros.provider_models import PROVIDER_KINDS, connection_id

        self.code, self.reason = PROVIDER_POLICY_REFUSAL, "missing_credential"
        self.connection = connection_id(provider, connection)
        self.provider = provider
        where = (f"the {self.connection} connection" if connection
                 else getattr(PROVIDER_KINDS.get(provider), "label", "") or "this route")
        self.route_caution = self.display_message = (
            f"This request could not get an API key for {where}, so {model or 'the model'} was not asked. "
            "Check the connection in Settings › Accounts and keys, or choose another model."
        )
        ProviderPolicyRefusal.__init__(self, "missing_credential: this request had no API key; nothing was sent")


def require_key(target: Mapping[str, Any]) -> None:
    if not target.get("keyless") and not str(target.get("api_key") or "").strip():
        raise CredentialMissing(str(target.get("provider") or ""), str(target.get("connection") or ""),
                                str(target.get("resolved_model") or target.get("requested_model") or ""))
