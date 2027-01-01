from inspect import signature
from unittest.mock import MagicMock, mock_open, patch

import pytest

from facade import SmartClassFacade
from models.exceptions import ResourceNotFoundError
from services.github_client import GitHubClient
from services.insights_service import InsightsService
from services.repo_comparison_service import RepoComparisonService
from strategies.similarity_strategy import TokenShingleSimilarity


# תוקן: patch ל-requests.get ולא ל-Session.get
@patch('services.github_client.requests.get')
def test_github_client_parse_and_fetch(mock_get):
    client = GitHubClient(token="fake_token")
    assert client.parse_repo_url("https://github.com/user/repo") == ("user", "repo")

    # Mock tree response
    mock_tree_response = MagicMock()
    mock_tree_response.status_code = 200
    mock_tree_response.json.return_value = {"tree": [{"path": "main.py", "type": "blob", "size": 100}]}

    # Mock file content response
    mock_file_response = MagicMock()
    mock_file_response.status_code = 200
    mock_file_response.text = "print('hello')"

    # מגדירים את הסדר של התגובות
    mock_get.side_effect = [mock_tree_response, mock_file_response]

    sources = client.fetch_code("https://github.com/user/repo")
    assert "main.py" in sources
    assert sources["main.py"] == "print('hello')"


def test_repo_comparison_service_is_scoped_by_course(repo):
    github_client = MagicMock()
    github_client.fetch_code.return_value = {"main.py": "def foo(a, b): return a + b"}
    service = RepoComparisonService(repo, github_client, TokenShingleSimilarity())

    csv_text = (
        'Email Address,"Link to your Ex1 repository (@ Github)\n"\n'
        "a@test.com,https://github.com/user/repo\nb@test.com,https://github.com/other/repo\nc@test.com,\n"
    )
    assert service.import_repos_csv("c1", csv_text) == {"added": 2, "updated": 0, "skipped": 1}
    assert service.import_repos_csv("c1", csv_text) == {"added": 0, "updated": 2, "skipped": 1}
    assert (service.count("c1"), service.count("c2")) == (2, 0)

    result = service.compare("c1", "https://github.com/user/repo")
    assert result["compared_count"] == 1 and result["similarity"] == 100.0 and result["flagged"]
    with pytest.raises(ResourceNotFoundError):
        service.compare("c2", "https://github.com/user/repo")


def test_insights_are_saved_under_their_course(repo):
    ai = MagicMock()
    ai.summarize_content.return_value = "סיכום"
    ai.review_homework.return_value = "יפה"
    service = InsightsService(repo, ai)

    assert service.summarize_lecture("s1", "c1", b"x", "text/plain") == {"summary": "סיכום"}
    assert service.review_homework("c1", "Email,Github link\na@x.co,https://github.com/u/r\nb@x.co,\n") == {
        "reviews": [{"name": "a@x.co", "repo": "https://github.com/u/r", "feedback": "יפה"}]
    }
    assert repo.rows("summaries")[0]["course_id"] == repo.rows("homework_reviews")[0]["course_id"] == "c1"


def test_facade_tunnel_url():
    log = (
        "Info: Requesting new quick Tunnel...\nhttps://old-tunnel.trycloudflare.com\n"
        "Info: Requesting new quick Tunnel...\nhttps://test-tunnel.trycloudflare.com\n"
    )
    facade = SmartClassFacade(*[MagicMock() for _ in signature(SmartClassFacade).parameters])
    with patch('facade.os.path.exists', return_value=True), patch('facade.open', mock_open(read_data=log)):
        assert facade.get_public_tunnel_url() == "https://test-tunnel.trycloudflare.com"
