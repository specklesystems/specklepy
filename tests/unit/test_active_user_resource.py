from unittest.mock import MagicMock

import pytest

from specklepy.api.inputs.user_inputs import UserProjectsFilter
from specklepy.api.resources.current.active_user_resource import ActiveUserResource

_EMPTY_PROJECTS = {"data": {"data": {"totalCount": 0, "cursor": None, "items": []}}}


def _resource() -> tuple[ActiveUserResource, MagicMock]:
    client = MagicMock()
    client.execute.return_value = _EMPTY_PROJECTS
    resource = ActiveUserResource(
        account=MagicMock(), basepath="", client=client, server_version=None
    )
    return resource, client


@pytest.mark.parametrize("method", ["get_projects", "get_projects_with_permissions"])
def test_projects_filter_leaves_out_unset_fields(method: str):
    resource, client = _resource()

    getattr(resource, method)(
        filter=UserProjectsFilter(search="tower", include_implicit_access=True)
    )

    (request,) = client.execute.call_args.args
    assert request.variable_values["filter"] == {
        "search": "tower",
        "includeImplicitAccess": True,
    }


@pytest.mark.parametrize("method", ["get_projects", "get_projects_with_permissions"])
def test_projects_filter_sends_fields_set_to_false(method: str):
    resource, client = _resource()

    getattr(resource, method)(filter=UserProjectsFilter(personal_only=False))

    (request,) = client.execute.call_args.args
    assert request.variable_values["filter"] == {"personalOnly": False}
