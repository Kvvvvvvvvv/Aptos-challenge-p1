from drf_spectacular.generators import SchemaGenerator


def test_openapi_describes_allocation_explanation_response():
    schema = SchemaGenerator().get_schema(public=True)

    operation = schema["paths"]["/api/orders/{order_id}/allocation-explanation/"]["get"]
    assert "200" in operation["responses"]
    assert "404" in operation["responses"]
