import http.client
import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from inference_routing_bench import versions
from inference_routing_bench.cli import main
from inference_routing_bench.versions import (COMPONENTS, NOT_COMPARED, Release, Row, VersionsError, compare, markdown,
                                              newest_ready, pinned_version, read_pins, report)

TODAY = date(2026, 10, 31)


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, *args):
        return json.dumps(self.payload).encode()


def serving(routes):
    """A urlopen stand-in: the payload whose path ends the requested URL, else an unreachable API. Also returns the requests seen."""
    seen = []

    def urlopen(request, timeout=None):
        seen.append(request)
        for suffix, payload in routes.items():
            if request.full_url.endswith(suffix):
                return FakeResponse(payload)
        raise OSError(f"no route for {request.full_url}")
    return urlopen, seen


class CompareTests(unittest.TestCase):
    def test_how_far_behind(self):
        self.assertEqual(compare("v1.0.0", "v1.0.0"), "current")
        self.assertEqual(compare("0.21.0", "v0.21.0"), "current")         # a pin without the v its tags carry
        self.assertEqual(compare("v0.33.0", "v0.33.1"), "patch behind")
        self.assertEqual(compare("v1.6.2", "v1.7.0"), "minor behind")
        self.assertEqual(compare("v0.21.0", "v1.0.0"), "major behind")
        self.assertEqual(compare("v4.3.1", "v4.3.0"), "current")          # a pin ahead of "latest" is not behind
        self.assertEqual(compare("v1.0.0-rc.1", "v1.0.0"), "unknown")

    def test_an_image_pin_is_compared_by_its_tag(self):
        self.assertEqual(pinned_version("ghcr.io/llm-d/llm-d-inference-sim:v1.0.0@sha256:" + "0" * 64), "v1.0.0")
        self.assertEqual(pinned_version("docker.io/vllm/vllm-openai-cpu:v0.21.0@sha256:" + "0" * 64), "v0.21.0")
        self.assertEqual(pinned_version("docker.io/envoyproxy/envoy:distroless-v1.33.2@sha256:" + "0" * 64), "v1.33.2")
        self.assertEqual(pinned_version("docker.io/library/python:3.12.12-slim-bookworm@sha256:" + "0" * 64), "3.12.12")
        self.assertEqual(pinned_version("v0.33.0"), "v0.33.0")
        with self.assertRaisesRegex(VersionsError, "tag"):
            pinned_version("ghcr.io/llm-d/llm-d-inference-sim@sha256:" + "0" * 64)   # a digest alone names no release

    def test_an_image_pinned_at_a_release_candidate_is_not_read_as_the_final_release(self):
        # The x.y.z was cut out of the tag and the rest dropped: an image at v0.34.0rc1 read as v0.34.0 and was reported
        # current once v0.34.0 was out, where the same pin written as a plain version (v1.0.0-rc.1) is "unknown".
        digest = "@sha256:" + "0" * 64
        for tag in ("v0.34.0rc1", "v1.0.0-rc.1", "v1.41.0-beta", "v2.0.0-alpha.2", "v2.0.0b1", "v1.0.0-RC2"):
            with self.subTest(tag=tag):
                self.assertEqual(pinned_version("docker.io/vllm/vllm-openai-cpu:" + tag + digest), tag)
        self.assertEqual(pinned_version("docker.io/envoyproxy/envoy:distroless-v1.41.0-rc.2" + digest), "v1.41.0-rc.2")
        for tag in ("3.12.12-bookworm", "3.12.12-alpine3.22", "3.12.12-slim-bookworm", "3.12.12-builder"):
            with self.subTest(tag=tag):                                          # a variant of the image is not a pre-release
                self.assertEqual(pinned_version("docker.io/library/python:" + tag + digest), "3.12.12")
        pins = {k: "v1.0.0" for k in COMPONENTS} | {"RENDER_IMAGE": "docker.io/vllm/vllm-openai-cpu:v1.0.0rc3" + digest}
        rows = {r.name: r for r in report(pins, fetch=lambda repo: Release("v1.0.0", date(2026, 10, 1)), today=TODAY)}
        self.assertEqual((rows["RENDER_IMAGE"].pinned, rows["RENDER_IMAGE"].status), ("v1.0.0rc3", "unknown"))
        self.assertTrue(rows["RENDER_IMAGE"].adoptable_now(TODAY))               # the final release is out and old enough
        self.assertEqual(rows["KIND_VERSION"].status, "current")

    def test_a_pin_at_a_release_candidate_is_ordered_against_the_releases(self):
        # v0.35.0rc1 against v0.34.0 was "unknown", which counts as behind: the report called the older release
        # adoptable and --strict failed until the pin was moved back to it.
        for pinned in ("v0.35.0rc1", "v0.34.1-rc.1", "v1.0.0-beta", "v1.0.0b2"):
            with self.subTest(pinned=pinned):
                self.assertEqual(compare(pinned, "v0.34.0"), "current")
        row = Row("RENDER_IMAGE", "vllm-project/vllm", "v0.35.0rc1", Release("v0.34.0", date(2026, 10, 1)))
        self.assertFalse(row.adoptable_now(TODAY))
        self.assertIn("0 of 1 behind upstream", markdown([row], TODAY))
        for pinned in ("v0.34.0rc1", "v0.33.0-rc.2"):                          # its own release, or a later one, is out
            self.assertEqual(compare(pinned, "v0.34.0"), "unknown")
        # and when the latest is too new, the release the candidate preceded is named once it is old enough
        releases = [Release("v0.35.0", date(2026, 10, 30)), Release("v0.34.0", date(2026, 10, 1)), Release("v0.33.0", date(2026, 9, 1))]
        self.assertEqual(newest_ready("v0.34.0rc1", releases, TODAY), releases[1])
        self.assertIsNone(newest_ready("v0.35.0rc1", releases, TODAY))


class GithubApiTests(unittest.TestCase):
    LATEST = {"tag_name": "v1.2.3", "published_at": "2026-10-20T08:00:00Z"}
    LISTING = [LATEST]

    def read(self, routes, env=None):
        urlopen, seen = serving(routes)
        with mock.patch.dict(os.environ, env or {}, clear=True), mock.patch.object(versions.urllib.request, "urlopen", urlopen):
            return versions.github_latest("o/r"), seen

    def test_the_latest_release_carries_its_tag_and_publish_date(self):
        release, _ = self.read({"/repos/o/r/releases?per_page=50": self.LISTING})
        self.assertEqual(release, Release("v1.2.3", date(2026, 10, 20)))

    def test_a_release_candidate_marked_latest_is_not_the_latest_release(self):
        rc = {"tag_name": "v0.33.0rc3", "published_at": "2026-11-02T08:00:00Z", "prerelease": False}
        stable = {"tag_name": "v0.32.0", "published_at": "2026-10-18T08:00:00Z", "prerelease": False}
        older = {"tag_name": "v0.31.0", "published_at": "2026-10-05T08:00:00Z", "prerelease": False}
        release, _ = self.read({"/releases?per_page=50": [rc, stable, older]})
        self.assertEqual(release, Release("v0.32.0", date(2026, 10, 18)))

    def test_drafts_and_prereleases_are_skipped(self):
        listing = [{"tag_name": "v2.0.0", "published_at": "2026-10-30T08:00:00Z", "draft": True},
                   {"tag_name": "v1.9.0", "published_at": "2026-10-29T08:00:00Z", "prerelease": True},
                   {"tag_name": "v1.8.0", "published_at": "2026-10-01T08:00:00Z"}]
        release, _ = self.read({"/releases?per_page=50": listing})
        self.assertEqual(release.tag, "v1.8.0")

    def test_the_highest_version_wins_over_a_later_backport(self):
        listing = [{"tag_name": "v1.20.5", "published_at": "2026-11-01T08:00:00Z"},
                   {"tag_name": "v1.21.0", "published_at": "2026-10-20T08:00:00Z"}]
        release, _ = self.read({"/releases?per_page=50": listing})
        self.assertEqual(release.tag, "v1.21.0")

    def test_a_repository_without_a_plain_release_falls_back_to_the_latest_endpoint(self):
        listing = [{"tag_name": "release-2026.10", "published_at": "2026-10-01T08:00:00Z"}]
        release, seen = self.read({"/releases?per_page=50": listing, "/releases/latest": self.LATEST})
        self.assertEqual(release.tag, "v1.2.3")
        self.assertEqual(len(seen), 2)

    def test_an_unexpected_answer_is_a_versions_error(self):
        urlopen, _ = serving({"/releases?per_page=50": {"message": "Not Found"}})
        with mock.patch.object(versions.urllib.request, "urlopen", urlopen):
            with self.assertRaisesRegex(VersionsError, "latest release"):
                versions.github_latest("o/r")

    def test_a_token_raises_the_rate_limit_and_none_sends_no_header(self):
        _, seen = self.read({"/releases?per_page=50": self.LISTING}, env={"GH_TOKEN": "t0k"})
        self.assertEqual(seen[0].get_header("Authorization"), "Bearer t0k")
        _, seen = self.read({"/releases?per_page=50": self.LISTING})
        self.assertIsNone(seen[0].get_header("Authorization"))

    def test_an_answer_cut_short_is_a_versions_error(self):
        # http.client.IncompleteRead is neither an OSError nor a ValueError: `irb versions` ended in a traceback.
        class CutShort(FakeResponse):
            def read(self, *args):
                raise http.client.IncompleteRead(b"[{", 500)
        with mock.patch.object(versions.urllib.request, "urlopen", lambda request, timeout=None: CutShort(None)):
            for lookup in (versions.github_latest, versions.github_stable, lambda repo: versions.github_release_body(repo, "v1.0.0")):
                with self.assertRaisesRegex(VersionsError, "IncompleteRead"):
                    lookup("o/r")

    def test_the_release_notes_come_back_as_text(self):
        urlopen, _ = serving({"/releases/tags/v1.2.3": {"body": "notes"}})
        with mock.patch.object(versions.urllib.request, "urlopen", urlopen):
            self.assertEqual(versions.github_release_body("o/r", "v1.2.3"), "notes")

    def test_an_unreachable_api_is_a_versions_error_for_both_lookups(self):
        urlopen, _ = serving({})
        with mock.patch.object(versions.urllib.request, "urlopen", urlopen):
            with self.assertRaisesRegex(VersionsError, "latest release"):
                versions.github_latest("o/r")
            with self.assertRaisesRegex(VersionsError, "release notes"):
                versions.github_release_body("o/r", "v1.2.3")


class ReportTests(unittest.TestCase):
    def test_every_component_has_a_pin_in_versions_env(self):
        pins = read_pins()
        self.assertEqual(set(COMPONENTS) - set(pins), set())
        self.assertEqual(pinned_version(pins["SIM_IMAGE"]), "v1.2.0")
        self.assertEqual(pins["ROUTER_VERSION"], "v1.0.0")

    def test_every_pin_is_compared_or_says_why_not(self):
        # a new line in versions.env has to be mapped to the repository that releases it, or listed with its reason
        pins = read_pins()
        self.assertEqual(set(pins), set(COMPONENTS) | set(NOT_COMPARED))
        self.assertEqual(set(COMPONENTS) & set(NOT_COMPARED), set())

    def test_the_router_pins_move_together(self):
        # ROUTER_VERSION is what the report compares; the chart commit and the picker image must be that release
        pins = read_pins()
        self.assertEqual(pinned_version(pins["EPP_IMAGE"]), pins["ROUTER_VERSION"])

    def test_a_missing_pin_is_an_error_not_a_skipped_row(self):
        with self.assertRaisesRegex(VersionsError, "GIE_VERSION"):
            report({k: "v1.0.0" for k in COMPONENTS if k != "GIE_VERSION"}, fetch=lambda repo: Release("v1.0.0"))

    def test_rows_follow_the_component_order_and_use_the_fetched_release(self):
        rows = report({k: "v1.0.0" for k in COMPONENTS}, fetch=lambda repo: Release("v1.0.1", date(2026, 10, 1)))
        self.assertEqual([r.name for r in rows], list(COMPONENTS))
        self.assertEqual({r.status for r in rows}, {"patch behind"})

    def test_the_default_fetch_is_looked_up_when_called(self):
        with mock.patch.object(versions, "github_latest", return_value=Release("v1.0.0")) as fake:
            report({k: "v1.0.0" for k in COMPONENTS})
        self.assertEqual(fake.call_count, len(COMPONENTS))


class EarlierReleaseTests(unittest.TestCase):
    # The simulator on 17 Nov 2026: v1.2.0 (10 Nov) is too new, v1.1.0 (3 Nov) has just turned 14 days old
    SIM = [Release("v1.2.0", date(2026, 11, 10)), Release("v1.1.0", date(2026, 11, 3)), Release("v1.0.0", date(2026, 10, 1))]
    DAY = date(2026, 11, 17)

    def test_the_newest_release_past_the_pin_that_is_old_enough(self):
        self.assertEqual(newest_ready("v1.0.0", self.SIM, self.DAY), Release("v1.1.0", date(2026, 11, 3)))
        self.assertIsNone(newest_ready("v1.0.0", self.SIM, self.DAY - timedelta(days=1)))
        self.assertIsNone(newest_ready("v1.1.0", self.SIM, self.DAY))
        self.assertIsNone(newest_ready("main", self.SIM, self.DAY))
        self.assertIsNone(newest_ready("v1.0.0", [Release("v1.1.0")], self.DAY))

    def test_report_looks_for_one_only_when_the_latest_is_too_new(self):
        seen = []
        def every(repo):
            seen.append(repo)
            return self.SIM
        pins = {**read_pins(), **{k: "v1.0.0" for k in COMPONENTS}}
        rows = report(pins, fetch=lambda repo: self.SIM[0], fetch_all=every, today=self.DAY)
        self.assertEqual(len(seen), len(COMPONENTS))
        self.assertEqual({r.ready.tag for r in rows}, {"v1.1.0"})
        seen.clear()
        rows = report(pins, fetch=lambda repo: self.SIM[0], fetch_all=every, today=date(2026, 11, 30))
        self.assertEqual(seen, [])
        self.assertEqual({r.ready for r in rows}, {None})

    def test_the_stable_releases_come_highest_version_first(self):
        listing = [{"tag_name": "v1.1.0", "published_at": "2026-11-03T08:00:00Z"},
                   {"tag_name": "v1.2.0", "published_at": "2026-11-10T08:00:00Z"},
                   {"tag_name": "v1.3.0-rc.1", "published_at": "2026-11-11T08:00:00Z"},
                   {"tag_name": "v1.0.0", "published_at": "2026-10-01T08:00:00Z"}]
        urlopen, _ = serving({"/releases?per_page=50": listing})
        with mock.patch.object(versions.urllib.request, "urlopen", urlopen):
            self.assertEqual([r.tag for r in versions.github_stable("o/r")], ["v1.2.0", "v1.1.0", "v1.0.0"])

    def test_markdown_names_it_and_does_not_count_the_pin_as_waiting(self):
        row = Row("SIM_IMAGE", "llm-d/llm-d-inference-sim", "v1.0.0", self.SIM[0], self.SIM[1])
        text = markdown([row], self.DAY)
        self.assertIn("published 2026-11-10, adoptable from 2026-11-24; **v1.1.0** (published 2026-11-03) is adoptable now |", text)
        self.assertIn("1 of 1 behind upstream\n", text)


class MarkdownTests(unittest.TestCase):
    def row(self, pinned, tag, published):
        return Row("ROUTER_VERSION", "llm-d/llm-d-router", pinned, Release(tag, published))

    def test_a_release_younger_than_two_weeks_is_too_new(self):
        fresh = self.row("v1.0.0", "v1.0.1", date(2026, 10, 25))
        self.assertTrue(fresh.too_new(TODAY))
        self.assertEqual(fresh.adoptable_on, date(2026, 11, 8))
        text = markdown([fresh], TODAY)
        self.assertIn("1 of 1 behind upstream, 1 of them too new to adopt yet", text)
        self.assertIn("patch behind; published 2026-10-25, adoptable from 2026-11-08", text)

    def test_an_old_enough_release_is_adoptable_and_current_pins_say_so(self):
        old = self.row("v0.9.0", "v1.0.0", date(2026, 10, 1))
        self.assertFalse(old.too_new(TODAY))
        text = markdown([old, self.row("v1.0.0", "v1.0.0", date(2026, 10, 25))], TODAY)
        self.assertIn("1 of 2 behind upstream\n", text)
        self.assertIn("major behind; published 2026-10-01, adoptable |", text)
        self.assertIn("| v1.0.0 | v1.0.0 | current |", text)
        self.assertIn("ROUTER_VERSION, ROUTER_COMMIT and EPP_IMAGE are one bump", text)
        self.assertIn("Not compared: KIND_NODE_IMAGE (chosen from the kind release's notes", text)
        self.assertIn("PYTHON_IMAGE (CPython publishes tags", text)


class NodeImageTests(unittest.TestCase):
    NOTES = ("Images pre-built for this release:\n* v1.37.0: `kindest/node:v1.37.0@sha256:" + "a" * 64 + "`\n"
             "* v1.36.4: `kindest/node:v1.36.4@sha256:" + "b" * 64 + "`\n")

    def test_the_pinned_node_image_must_be_one_the_kind_release_lists(self):
        pins = {"KIND_VERSION": "v0.33.0", "KIND_NODE_IMAGE": "kindest/node:v1.37.0@sha256:" + "a" * 64}
        seen = []
        def body(repo, tag):
            seen.append((repo, tag)); return self.NOTES
        self.assertTrue(versions.node_image_listed(pins, body))
        self.assertEqual(seen, [("kubernetes-sigs/kind", "v0.33.0")])
        pins["KIND_NODE_IMAGE"] = "kindest/node:v1.37.0@sha256:" + "c" * 64      # same tag, another release's build
        self.assertFalse(versions.node_image_listed(pins, body))

    def test_a_missing_node_image_pin_is_an_error_like_any_other_missing_pin(self):
        # Only the compared pins were looked for. Without KIND_NODE_IMAGE every release was fetched and compared, and then
        # the node image check ended the command in a KeyError traceback with no table written.
        pins = {k: v for k, v in read_pins().items() if k != "KIND_NODE_IMAGE"}
        with mock.patch.object(versions, "read_pins", return_value=pins), \
                mock.patch.object(versions, "github_latest", return_value=Release("v0.33.0", date(2026, 1, 1))), \
                mock.patch.object(versions, "github_stable", return_value=[]), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(["versions"]), 2)
        self.assertIn("deploy/versions.env has no KIND_NODE_IMAGE", err.getvalue())

    def test_a_pin_without_its_digest_fails_though_the_notes_contain_it(self):
        # "kindest/node:v1.37.0" is a substring of the listed reference, so a plain `in` passed it; the pin named a tag,
        # which the next kind release can rebuild, not the build the notes list.
        pins = {"KIND_VERSION": "v0.33.0", "KIND_NODE_IMAGE": "kindest/node:v1.37.0"}
        self.assertFalse(versions.node_image_listed(pins, lambda repo, tag: self.NOTES))
        pins["KIND_NODE_IMAGE"] = "kindest/node:v1.37.0@sha256:" + "a" * 63        # a digest cut short is no digest
        self.assertFalse(versions.node_image_listed(pins, lambda repo, tag: self.NOTES))

    def test_the_committed_node_image_is_pinned_by_digest(self):
        self.assertRegex(read_pins()["KIND_NODE_IMAGE"], r"^kindest/node:v\d+\.\d+\.\d+@sha256:[0-9a-f]{64}$")

    def test_the_committed_pins_pass_against_the_real_notes_shape(self):
        pins = read_pins()
        notes = f"* {pins['KIND_NODE_IMAGE'].split(':')[1].split('@')[0]}: `{pins['KIND_NODE_IMAGE']}`"
        self.assertTrue(versions.node_image_listed(pins, lambda repo, tag: notes))

    def test_markdown_says_whether_the_node_image_is_listed(self):
        row = Row("KIND_VERSION", "kubernetes-sigs/kind", "v0.33.0", Release("v0.33.0", TODAY))
        self.assertIn("Node image: listed, digest and all", markdown([row], TODAY, node_image_ok=True))
        self.assertIn("**not among the images", markdown([row], TODAY, node_image_ok=False))
        self.assertNotIn("Node image:", markdown([row], TODAY))

    def test_cli_fails_when_the_node_image_is_not_listed(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(versions, "github_latest", return_value=Release("v0.33.0", date(2026, 1, 1))), \
                mock.patch.object(versions, "github_stable", return_value=[]), \
                mock.patch.object(versions, "github_release_body", return_value="nothing here"), \
                redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(main(["versions"]), 1)
        self.assertIn("not an image the pinned kind release lists", err.getvalue())


class CliTests(unittest.TestCase):
    def run_cli(self, *argv, published, stable=None):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(versions, "github_latest", return_value=Release("v9.9.9", published)), \
                mock.patch.object(versions, "github_stable", return_value=stable or []), \
                mock.patch.object(versions, "github_release_body", return_value=read_pins()["KIND_NODE_IMAGE"]), \
                redirect_stdout(out), redirect_stderr(err):
            code = main(["versions", *argv])
        return code, out.getvalue(), err.getvalue()

    def test_strict_fails_only_on_releases_old_enough_to_adopt(self):
        code, out, _ = self.run_cli("--strict", published=date.today() - timedelta(days=30))
        self.assertEqual(code, 1)
        self.assertIn(f"{len(COMPONENTS)} of {len(COMPONENTS)} behind upstream", out)
        code, _, err = self.run_cli("--strict", published=date.today() - timedelta(days=3))
        self.assertEqual(code, 0)
        self.assertIn("too new to adopt yet: KIND_VERSION v9.9.9", err)

    def test_strict_fails_when_an_earlier_release_is_old_enough_though_the_latest_is_not(self):
        old = date.today() - timedelta(days=20)
        stable = [Release("v9.9.9", date.today() - timedelta(days=3)), Release("v9.9.8", old)]
        code, out, err = self.run_cli("--strict", published=date.today() - timedelta(days=3), stable=stable)
        self.assertEqual(code, 1)
        self.assertIn(f"**v9.9.8** (published {old}) is adoptable now", out)
        self.assertIn("(v9.9.8 is adoptable now)", err)

    def test_without_strict_it_only_reports(self):
        self.assertEqual(self.run_cli(published=date.today() - timedelta(days=30))[0], 0)

    def test_an_unreachable_api_is_an_error(self):
        with mock.patch.object(versions, "github_latest", side_effect=VersionsError("llm-d/llm-d-router: offline")), \
                mock.patch.object(versions, "github_release_body", return_value=""), \
                redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(["versions"]), 2)
        self.assertIn("offline", err.getvalue())

    def test_json_rows_carry_the_dates_a_tool_needs(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = f"{d}/versions.json"
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(versions, "github_latest", return_value=Release("v9.9.9", date(2026, 10, 27))), \
                    mock.patch.object(versions, "github_stable", return_value=[]), \
                    mock.patch.object(versions, "github_release_body", return_value=read_pins()["KIND_NODE_IMAGE"]), \
                    redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(main(["versions", "--json", path, "-o", f"{d}/versions.md"]), 0)
            rows = json.loads(Path(path).read_text())
        self.assertEqual([r["name"] for r in rows[:-1]], list(COMPONENTS))
        self.assertEqual(rows[-1], {"name": "KIND_NODE_IMAGE", "check": "listed in the pinned kind release's notes", "ok": True})
        rows = rows[:-1]
        self.assertEqual(rows[0]["latest"], "v9.9.9")
        self.assertEqual(rows[0]["adoptable_on"], "2026-11-10")
        self.assertEqual({r["status"] for r in rows}, {"major behind"})
        self.assertEqual({(r["ready"], r["ready_published"]) for r in rows}, {(None, None)})

    def test_the_json_rows_land_in_a_folder_that_did_not_exist(self):
        # -o makes its folder; --json did not, and it is written first: `irb versions -o out/pins.md --json out/pins.json`
        # in a fresh checkout looked every release up and then wrote neither file.
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            code, _, err = self.run_cli("--json", f"{d}/out/pins.json", "-o", f"{d}/out/pins.md", published=date.today() - timedelta(days=30))
            self.assertEqual(code, 0, err)
            self.assertEqual(len(json.loads(Path(d, "out/pins.json").read_text())), len(COMPONENTS) + 1)
            self.assertIn("## Pinned versions", Path(d, "out/pins.md").read_text())


if __name__ == "__main__":
    unittest.main()
