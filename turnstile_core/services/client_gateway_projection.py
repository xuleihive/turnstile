from __future__ import annotations

from datetime import datetime
from uuid import UUID

from ..domain.client_gateway import GatewayUserGrantState, GatewayUserIdentity
from ..domain.ledger import LedgerProtocolConflict
from ..integrations.atomic_ledger import AtomicTableLedger, LedgerCompareFailed
from ..integrations.ledger import application_map_partition_key


class GatewayUserGrantProjection(AtomicTableLedger):
    def verify(self, state: GatewayUserGrantState) -> None:
        identity = state.identity
        current = self._read(f"client-user|{identity.gateway_profile_id}", f"G|{identity.grant_id}")
        observed = GatewayUserGrantState.model_validate(current[0]) if current is not None else None
        if (observed is None or observed.identity != identity or observed.active != state.active
            or observed.expires_at < state.expires_at
            or observed.image_revision != state.image_revision
            or observed.image_expires_at != state.image_expires_at
            or observed.role_allowed_models != state.role_allowed_models):
            raise LedgerCompareFailed("User gateway authorization readback differs")

    def revoke(
        self, grant_id: UUID, gateway_profile_id: UUID, *, grant_revision: int,
        user_revision: int, permission_revision: int, now: datetime,
        image_revision: int,
    ) -> bool:
        current = self._read(f"client-user|{gateway_profile_id}", f"G|{grant_id}")
        if current is None:
            return True
        previous = GatewayUserGrantState.model_validate(current[0])
        if (previous.identity.grant_id != grant_id
            or previous.identity.gateway_profile_id != gateway_profile_id):
            raise LedgerProtocolConflict("Gateway revocation has a foreign identity")
        if not previous.active:
            return True
        versions = {
            "grant_revision": grant_revision, "user_revision": user_revision,
            "permission_revision": permission_revision,
        }
        if any(getattr(previous.identity, key) > value for key, value in versions.items()):
            return False
        if previous.image_revision > image_revision:
            return False
        return self.publish(GatewayUserGrantState(
            identity=previous.identity.model_copy(update=versions), active=False, expires_at=now,
            image_revision=image_revision, image_expires_at=previous.image_expires_at,
        ))

    def publish_application_binding(
        self, identity: GatewayUserIdentity, source_apim_subscription_id: str,
    ) -> None:
        partition = application_map_partition_key(identity.gateway_profile_id)
        source = self.read_entity(partition, source_apim_subscription_id)
        if (source is None or source.get("ApplicationId") != str(identity.application_id)
            or source.get("ApplicationStatus") != "active"
            or source.get("SubscriptionState") != "active"
            or source.get("ScopeExists") is not True):
            raise LedgerProtocolConflict("The original application admission is unavailable")
        fields = (
            "ApplicationId", "ApplicationSlug", "ApplicationName", "ApplicationType",
            "ApplicationStatus", "OrganizationId", "OrganizationName", "DepartmentId",
            "DepartmentName", "SubscriptionState", "ScopeExists",
        )
        properties = {field: source[field] for field in fields}
        current = self.read_versioned_entity(partition, identity.apim_subscription_id)
        if current is not None and current[0].get("ApplicationId") != str(identity.application_id):
            raise LedgerProtocolConflict("User subscription is mapped to a foreign application")
        if current is not None and all(
            type(current[0].get(field)) is type(value) and current[0].get(field) == value
            for field, value in properties.items()
        ):
            return
        if not self.replace_if_match(
            partition, identity.apim_subscription_id, properties,
            current[1] if current is not None else None,
        ):
            raise LedgerCompareFailed("User application binding changed during publication")
        readback = self.read_entity(partition, identity.apim_subscription_id)
        if readback is None or any(
            readback.get(field) != value for field, value in properties.items()
        ):
            raise LedgerCompareFailed("User application binding readback is incomplete")

    def publish(self, state: GatewayUserGrantState) -> bool:
        identity = state.identity
        partition = f"client-user|{identity.gateway_profile_id}"
        row_key = f"G|{identity.grant_id}"
        current = self._read(partition, row_key)
        etag = None
        if current is not None:
            previous = GatewayUserGrantState.model_validate(current[0])
            for field in ("user_id", "grant_id", "installation_id", "gateway_profile_id"):
                if getattr(previous.identity, field) != getattr(identity, field):
                    raise LedgerProtocolConflict("Gateway grant projection has a foreign identity")
            versions = ("permission_revision", "user_revision", "grant_revision")
            if any(
                getattr(previous.identity, field) > getattr(identity, field) for field in versions
            ) or previous.image_revision > state.image_revision:
                return False
            same_version = all(
                getattr(previous.identity, field) == getattr(identity, field) for field in versions
            ) and previous.image_revision == state.image_revision
            if same_version:
                if (previous.identity != identity
                    or previous.image_expires_at != state.image_expires_at):
                    raise LedgerProtocolConflict(
                        "Gateway grant identity changed without a revision",
                    )
                if not previous.active and state.active:
                    return False
                if previous.active == state.active and previous.expires_at >= state.expires_at:
                    return False
            etag = current[1]
        if not self.replace_if_match(
            partition, row_key, {"Document": state.model_dump_json()}, etag,
        ):
            raise LedgerCompareFailed("Gateway grant projection changed during publication")
        return True