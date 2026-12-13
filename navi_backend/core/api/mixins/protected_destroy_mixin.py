from django.db.models import ProtectedError
from rest_framework import status
from rest_framework.exceptions import APIException


class InUseError(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = (
        "This is used by a reward or promotion (possibly a deleted one), so it "
        "can't be deleted. Archive it instead."
    )
    default_code = "in_use"


class ProtectedDestroyMixin:
    """Answer 409 instead of 500 when other rows PROTECT the one being deleted."""

    def perform_destroy(self, instance):
        try:
            super().perform_destroy(instance)  # type: ignore[misc]
        except ProtectedError as exc:
            raise InUseError from exc
