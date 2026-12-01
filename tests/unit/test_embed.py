import httpx
import pytest

from monsoonmind.ingest.embed import (
    ApiEmbedder,
    EmbeddingError,
    FakeEmbedder,
    cosine,
    fit,
)


def make_client(handler):
    return httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url="https://example.test",
        headers={"Authorization": "Bearer test-key"},
    )


def response(vectors):
    return httpx.Response(
        200,
        json={"data": [{"index": i, "embedding": vector} for i, vector in enumerate(vectors)]},
    )


def test_fit_truncates_and_normalizes():
    result = fit([3.0, 4.0, 100.0], 2)
    assert result == pytest.approx([0.6, 0.8])


def test_fit_rejects_short_vector():
    with pytest.raises(EmbeddingError, match="returned 2 numbers"):
        fit([1.0, 2.0], 3)


def test_cosine_of_identical_normalized_vectors():
    vector = fit([3.0, 4.0], 2)
    assert cosine(vector, vector) == pytest.approx(1.0)


def test_fake_embedder_is_deterministic():
    fake = FakeEmbedder(dims=64)
    assert fake.one("monsoon rain") == fake.one("monsoon rain")


def test_fake_embedder_empty_text_returns_unit_vector():
    vector = FakeEmbedder(dims=8).one("")
    assert vector == [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]


@pytest.mark.asyncio
async def test_api_embedder_sends_payload_and_sorts_results():
    def handler(request):
        assert request.url.path == "/embeddings"
        assert request.headers["Authorization"] == "Bearer test-key"
        body = request.read()
        assert b'"dimensions":2' in body
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": 1, "embedding": [0.0, 1.0]},
                    {"index": 0, "embedding": [1.0, 0.0]},
                ]
            },
        )

    client = make_client(handler)
    embedder = ApiEmbedder(
        "https://example.test",
        "test-key",
        "test-model",
        2,
        client=client,
    )

    try:
        vectors = await embedder.embed(["first", "second"])
        assert vectors == [[1.0, 0.0], [0.0, 1.0]]
        assert embedder.requests == 1
    finally:
        await embedder.aclose()


@pytest.mark.asyncio
async def test_api_embedder_retries_429():
    attempts = []
    waits = []

    async def sleep(seconds):
        waits.append(seconds)

    def handler(request):
        attempts.append(1)
        if len(attempts) == 1:
            return httpx.Response(
                429,
                headers={"retry-after": "3"},
                text="rate limited",
            )
        return response([[3.0, 4.0]])

    client = make_client(handler)
    embedder = ApiEmbedder(
        "https://example.test",
        "key",
        "model",
        2,
        client=client,
        sleep=sleep,
    )

    try:
        result = await embedder.embed(["rain"])
        assert result[0] == pytest.approx([0.6, 0.8])
        assert len(attempts) == 2
        assert waits == [3.0]
    finally:
        await embedder.aclose()


@pytest.mark.asyncio
async def test_api_embedder_does_not_retry_401():
    attempts = []

    def handler(request):
        attempts.append(1)
        return httpx.Response(401, text="unauthorized")

    client = make_client(handler)
    embedder = ApiEmbedder(
        "https://example.test",
        "key",
        "model",
        2,
        client=client,
    )

    try:
        with pytest.raises(EmbeddingError) as error:
            await embedder.embed(["rain"])
        assert error.value.status == 401
        assert len(attempts) == 1
    finally:
        await embedder.aclose()


@pytest.mark.asyncio
async def test_api_embedder_falls_back_to_single_text_on_400():
    batch_sizes = []

    def handler(request):
        import json

        body = json.loads(request.content)
        batch_sizes.append(len(body["input"]))
        if len(body["input"]) > 1:
            return httpx.Response(400, text="batch unsupported")
        return response([[1.0, 0.0]])

    client = make_client(handler)
    embedder = ApiEmbedder(
        "https://example.test",
        "key",
        "model",
        2,
        batch=2,
        client=client,
    )

    try:
        result = await embedder.embed(["first", "second"])
        assert len(result) == 2
        assert batch_sizes == [2, 1, 1]
        assert embedder.batch == 1
    finally:
        await embedder.aclose()


@pytest.mark.asyncio
async def test_api_embedder_falls_back_when_vector_count_is_wrong():
    batch_sizes = []

    def handler(request):
        import json

        body = json.loads(request.content)
        batch_sizes.append(len(body["input"]))
        if len(body["input"]) > 1:
            return response([[1.0, 0.0]])
        return response([[1.0, 0.0]])

    client = make_client(handler)
    embedder = ApiEmbedder(
        "https://example.test",
        "key",
        "model",
        2,
        batch=2,
        client=client,
    )

    try:
        result = await embedder.embed(["first", "second"])
        assert len(result) == 2
        assert batch_sizes == [2, 1, 1]
    finally:
        await embedder.aclose()


def test_api_embedder_prepares_gemini_embedding_2_template():
    embedder = ApiEmbedder(
        "https://example.test",
        "key",
        "gemini-embedding-2",
        2,
    )
    try:
        assert embedder._prepare("rain report", False) == ("title: none | text: rain report")
        assert embedder._prepare("rain tomorrow?", True) == (
            "task: search result | query: rain tomorrow?"
        )
    finally:
        import asyncio

        asyncio.run(embedder.aclose())
