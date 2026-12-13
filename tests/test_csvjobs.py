"""The person's job lists read from CSV, and job descriptions read from pages."""

from __future__ import annotations

from pathlib import Path

import pytest

from aihawk.config import ConfigError
from aihawk.csvjobs import read_jobs_csv, read_jobs_folder
from aihawk.describe import from_page, html_to_text, lever_api


def write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8-sig")
    return path


def test_header_names_are_matched_loosely(tmp_path: Path) -> None:
    path = write(tmp_path / "a.csv", "Job Link,Company Name,Job Title\nhttps://x.com/1,Acme,Engineer\n,Nobody,No link\nhttps://x.com/1,Acme,Twice\n")
    jobs = read_jobs_csv(path)
    assert [(job.company, job.title, job.url) for job in jobs] == [("Acme", "Engineer", "https://x.com/1")]
    assert jobs[0].id == jobs[0].apply_url == "https://x.com/1"


def test_a_jobright_export(tmp_path: Path) -> None:
    path = write(tmp_path / "a.csv", "company,role,direct_apply_link,salary\nAcme,\"Engineer, Backend\",https://x.com/1,$120K/yr\n")
    assert [(job.company, job.title, job.url) for job in read_jobs_csv(path)] == [("Acme", "Engineer, Backend", "https://x.com/1")]


def test_a_file_without_header_is_company_title_link(tmp_path: Path) -> None:
    path = write(tmp_path / "a.csv", "Acme,Engineer,https://x.com/1\nGlobex,\"Developer, Backend\",https://x.com/2\n")
    assert [(job.company, job.title) for job in read_jobs_csv(path)] == [("Acme", "Engineer"), ("Globex", "Developer, Backend")]


def test_an_unknown_header_is_explained(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="first row"):
        read_jobs_csv(write(tmp_path / "a.csv", "foo,bar,baz\n1,2,3\n"))


def test_folder_keeps_file_and_row_order(tmp_path: Path) -> None:
    write(tmp_path / "2.csv", "company,title,url\nB,T,https://x.com/b\nA,T,https://x.com/a\n")
    write(tmp_path / "1.csv", "company,title,url\nC,T,https://x.com/c\nB,T,https://x.com/b\n")
    assert [job.company for job in read_jobs_folder(tmp_path)] == ["C", "B", "A"]
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(ConfigError, match="no CSV"):
        read_jobs_folder(empty)


def test_html_to_text() -> None:
    assert html_to_text("<p>We need:</p><ul><li>Java &amp; Spring</li><li>AWS</li></ul><script>x()</script>") == "We need:\n- Java & Spring\n- AWS"


def test_description_from_json_ld() -> None:
    page = (
        '<html><head><script type="application/ld+json">{"@context":"https://schema.org","@graph":[{"@type":"Organization"},'
        '{"@type":"JobPosting","description":"&lt;p&gt;' + "Build backend services in Java. " * 10 + '&lt;/p&gt;"}]}</script></head>'
        "<body>short</body></html>"
    )
    assert from_page(page).startswith("Build backend services in Java.")


def test_description_from_visible_text_only_when_long_enough() -> None:
    assert from_page("<html><body><p>Please enable JavaScript</p></body></html>") == ""
    assert from_page("<html><body><p>" + "Responsibilities include building APIs. " * 20 + "</p></body></html>").startswith("Responsibilities")


def test_lever_api() -> None:
    assert lever_api("https://jobs.lever.co/acme/0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0/apply") == (
        "https://api.lever.co/v0/postings/acme/0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
    )
    assert lever_api("https://example.com/acme/1") == ""
