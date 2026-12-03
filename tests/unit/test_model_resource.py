from unittest.mock import MagicMock

from specklepy.api.inputs.model_inputs import DocumentCreateModelInput
from specklepy.api.resources.current.model_resource import ModelResource

_MODEL = {
    "id": "model-id",
    "name": "Architecture/Level 1",
    "displayName": "Level 1",
    "description": None,
    "createdAt": "2026-12-01T10:00:00.000Z",
    "updatedAt": "2026-12-01T10:00:00.000Z",
    "previewUrl": None,
    "author": None,
}


def _resource() -> tuple[ModelResource, MagicMock]:
    client = MagicMock()
    resource = ModelResource(
        account=MagicMock(), basepath="", client=client, server_version=None
    )
    return resource, client


def test_create_document_model_reads_back_the_created_model():
    resource, client = _resource()
    client.execute.side_effect = [
        {"data": {"data": {"data": {"id": "model-id"}}}},
        {"data": {"data": _MODEL}},
    ]

    model = resource.create_document_model(
        DocumentCreateModelInput(project_id="project-id", name="Architecture/Level 1")
    )

    assert model.id == "model-id"
    assert model.name == "Architecture/Level 1"
    create_request, get_request = (
        call.args[0] for call in client.execute.call_args_list
    )
    assert "documents" in create_request.payload["query"]
    assert "createModel" in create_request.payload["query"]
    assert create_request.variable_values == {
        "input": {"projectId": "project-id", "name": "Architecture/Level 1"}
    }
    assert get_request.variable_values == {
        "modelId": "model-id",
        "projectId": "project-id",
    }


def test_create_document_model_sends_the_optional_fields_that_are_set():
    resource, client = _resource()
    client.execute.side_effect = [
        {"data": {"data": {"data": {"id": "model-id"}}}},
        {"data": {"data": _MODEL}},
    ]

    resource.create_document_model(
        DocumentCreateModelInput(
            project_id="project-id",
            name="Level 1",
            description="First floor",
            parent_id="folder-id",
        )
    )

    (create_request,) = client.execute.call_args_list[0].args
    assert create_request.variable_values == {
        "input": {
            "projectId": "project-id",
            "name": "Level 1",
            "description": "First floor",
            "parentId": "folder-id",
        }
    }
