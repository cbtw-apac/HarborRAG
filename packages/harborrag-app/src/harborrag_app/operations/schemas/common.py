"""Base models and string types shared by every request and response schema.

``ApiModel`` trims surrounding whitespace from every string. A field whose
value must come back exactly as stored, such as answer text or a source item
ID that is a file path starting or ending with a space, uses ``VerbatimText``.
A route whose query parameters form one model uses ``RouteQuery``. An ID a
request names uses ``StorableId``, and a name it stores ``StorableText``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

VerbatimText = Annotated[str, StringConstraints(strip_whitespace=False)]
MAX_ID_CHARACTERS = 128
MAX_CONNECTION_REF_CHARACTERS = 192
"""The longest project ID, a slash and the longest connection ID, of 63 characters."""
STORABLE_ID_PATTERN = r"^[^\x00-\x1f\x7f]+$"
"""No control character: PostgreSQL cannot store a NUL, so sent on it reads as an outage."""
StorableId = Annotated[
    str,
    StringConstraints(min_length=1, max_length=MAX_ID_CHARACTERS, pattern=STORABLE_ID_PATTERN),
]
"""An ID a request names, in its path, query or body.

Wider than the rule for new IDs on purpose: a project imported from a connector file may
have an ID that rule refuses, and must stay reachable.
"""
StorableConnectionRef = Annotated[
    str,
    StringConstraints(
        min_length=1, max_length=MAX_CONNECTION_REF_CHARACTERS, pattern=STORABLE_ID_PATTERN
    ),
]
"""A ``project_id/connection_id`` a request names."""
StorableText = Annotated[str, StringConstraints(pattern=r"^[^\x00]*$")]
"""A name or description to store. It may hold line breaks, but no NUL."""
TENANT_QUERY_PARAMETER = "tenant_id"
"""Query parameter naming the tenant a ``/v1`` request acts in; the key check reads it."""


class ApiModel(BaseModel):
    """Strict base model for public request and response contracts."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class RouteQuery(ApiModel):
    """Strict base model for the query parameters of one ``/v1`` route.

    The route's model receives every query parameter, ``tenant_id`` included, which the
    key check reads for itself. The model drops that one and still refuses any other
    unknown parameter, so a typo stays a 422. A subclass that declares a ``tenant_id``
    field, which would always arrive empty, is refused when it is defined.
    """

    @classmethod
    def __pydantic_init_subclass__(cls, **kwargs: object) -> None:
        """Refuse a subclass with a field named or aliased ``tenant_id``.

        Args:
            **kwargs: Class keyword arguments, passed on to pydantic.

        Raises:
            TypeError: The subclass declares the key check's ``tenant_id``.
        """
        super().__pydantic_init_subclass__(**kwargs)
        for name, field in cls.model_fields.items():
            if TENANT_QUERY_PARAMETER in (name, field.alias):
                msg = f"{cls.__name__} may not declare {TENANT_QUERY_PARAMETER!r}; the key check reads it"
                raise TypeError(msg)

    @model_validator(mode="before")
    @classmethod
    def _drop_the_key_check_tenant(cls, data: object) -> object:
        """Remove the key check's ``tenant_id`` from the parameters."""
        if isinstance(data, Mapping) and TENANT_QUERY_PARAMETER in data:
            return {key: value for key, value in data.items() if key != TENANT_QUERY_PARAMETER}
        return data


class ApiError(BaseModel):
    """The body of every 4xx and 5xx response."""

    code: str = Field(description="Stable code; clients branch on this, never on message")
    message: str = Field(description="Human-readable; wording may change")
    details: dict[str, Any] | list[dict[str, Any]] | None = Field(
        description="Extra context, e.g. the failing fields for 422"
    )
    trace_id: str = Field(
        pattern=r"^[0-9a-f]{32}$", description="Find this request in the logs and traces"
    )


class Error(BaseModel):
    """Envelope of every 4xx and 5xx response, and of the SSE ``error`` event."""

    error: ApiError
