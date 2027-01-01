"""Compare the router, simulator and tools pinned in deploy/versions.env with what upstream has released since.

The cluster runs measure exact releases, so a result says which llm-d Router and which simulator it came from. The
cost is that a pin only moves when someone looks. `irb versions` looks: each pin, the latest release upstream and how
far behind the pin is. It reports; a bump stays a person's decision, because a new router can score differently and
the cluster workflow has to show it.

A newer release counts as adoptable only once it is MIN_RELEASE_AGE_DAYS old: a broken or compromised release is
usually caught and withdrawn within days, and a benchmark gains nothing from being first. When the newest release is
too new, an earlier one past the pin may already be old enough, and the report names it, so a fix that has aged is
not held back by the one released after it.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSIONS = ROOT / "deploy" / "versions.env"
# The GitHub repository that publishes each pinned release. Image pins are compared by the release inside their tag.
COMPONENTS = {
    "KIND_VERSION": "kubernetes-sigs/kind",
    "SIM_IMAGE": "llm-d/llm-d-inference-sim",
    "RENDER_IMAGE": "vllm-project/vllm",
    "ROUTER_VERSION": "llm-d/llm-d-router",
    "EPP_IMAGE": "llm-d/llm-d-router",
    "ENVOY_IMAGE": "envoyproxy/envoy",
    "GIE_VERSION": "kubernetes-sigs/gateway-api-inference-extension",
    "HELM_VERSION": "helm/helm",
}
# Pins that are not releases to compare, and why. Every line in versions.env is in COMPONENTS or here, so a new pin
# has to say which it is.
NOT_COMPARED = {
    "KIND_NODE_IMAGE": "chosen from the kind release's notes, which list the node images built for it",
    "PYTHON_IMAGE": "CPython publishes tags, not GitHub releases, and the image follows the 3.12 line, not the newest",
    "KIND_CONTEXT": "the kubectl context the scripts refuse to act outside of",
    "MODEL": "the model the render server tokenizes for; a name, not a release",
    "ROUTER_REPO": "where ROUTER_COMMIT is fetched from",
    "ROUTER_COMMIT": "the commit ROUTER_VERSION's tag points at; a bump changes both lines",
    "KIND_SHA256_LINUX_AMD64": "the checksum of the pinned download",
    "GIE_CRDS_SHA256": "the checksum of the pinned download",
    "HELM_SHA256_LINUX_AMD64": "the checksum of the pinned download",
}
SEMVER = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
# The release inside an image tag, with the pre-release marker that follows it when there is one (v0.34.0rc1,
# v1.0.0-rc.1, 2.0.0b1): cut down to x.y.z, a pin at a release candidate read as the final release. A variant of the
# image (-slim-bookworm, -alpine3.22) is not part of the version.
TAG_VERSION = re.compile(r"v?\d+\.\d+\.\d+(?:(?:[-.]?(?:rc|alpha|beta)[-.]?\d*|[ab]\d+)(?![a-z]))?", re.IGNORECASE)
# A pre-release of x.y.z, in the spellings TAG_VERSION keeps: newer than every release before x.y.z, older than x.y.z.
PRERELEASE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:[-.]?(?:rc|alpha|beta)[-.]?\d*|[ab]\d+)$", re.IGNORECASE)
MIN_RELEASE_AGE_DAYS = 14


class VersionsError(RuntimeError):
    pass


@dataclass(frozen=True)
class Release:
    tag: str
    published: date | None = None


@dataclass(frozen=True)
class Row:
    name: str
    repo: str
    pinned: str
    latest: Release
    # The newest release past the pin that is already old enough, when the latest is not.
    ready: Release | None = None

    @property
    def status(self) -> str:
        return compare(self.pinned, self.latest.tag)

    @property
    def adoptable_on(self) -> date | None:
        if self.latest.published is None:
            return None
        return self.latest.published + timedelta(days=MIN_RELEASE_AGE_DAYS)

    def too_new(self, today: date) -> bool:
        return self.status != "current" and self.adoptable_on is not None and today < self.adoptable_on

    def adoptable_now(self, today: date) -> bool:
        """A release past the pin can be taken today: the latest, or an earlier one when the latest is too new."""
        return self.status != "current" and (not self.too_new(today) or self.ready is not None)


def read_pins(path: Path = VERSIONS) -> dict[str, str]:
    pins = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            pins[key.strip()] = value.strip().strip('"')
    return pins


def pinned_version(value: str) -> str:
    """The release a pin names. For an image reference (registry/name:tag@sha256:...) it is the x.y.z inside the tag:
    `distroless-v1.33.2` is Envoy v1.33.2 and `3.12.12-slim-bookworm` is CPython 3.12.12; a pre-release keeps its
    marker (`v0.34.0rc1`), so it is not taken for the release it precedes. Else the value itself."""
    if "/" in value or "@" in value:
        name_tag = value.split("@", 1)[0].rsplit("/", 1)[-1]
        if ":" not in name_tag:
            raise VersionsError(f"{value}: an image pin needs a tag before its digest to compare")
        tag = name_tag.split(":", 1)[1]
        found = TAG_VERSION.search(tag)
        return found.group(0) if found else tag
    return value


def compare(pinned: str, latest: str) -> str:
    """current, patch/minor/major behind, or 'unknown' when either side is not plain x.y.z. A pin at a release candidate
    of a release still to come is ahead of the latest one, so it is current; 'unknown' would count as adoptable."""
    a, b, pre = SEMVER.match(pinned), SEMVER.match(latest), PRERELEASE.match(pinned)
    if pre and b and tuple(map(int, pre.groups())) > tuple(map(int, b.groups())):
        return "current"
    if not a or not b:
        return "current" if pinned.lstrip("v") == latest.lstrip("v") else "unknown"
    have, want = tuple(map(int, a.groups())), tuple(map(int, b.groups()))
    if have >= want:
        return "current"
    return "major behind" if have[0] < want[0] else "minor behind" if have[1] < want[1] else "patch behind"


def _github_json(path: str) -> object:
    """One GitHub API GET; GH_TOKEN or GITHUB_TOKEN raises the rate limit when set."""
    request = urllib.request.Request(f"https://api.github.com/{path}",
                                     headers={"Accept": "application/vnd.github+json", "User-Agent": "irb-versions"})
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=20) as response:   # noqa: S310 - fixed https API URL
            return json.load(response)
    except http.client.HTTPException as exc:
        # An answer cut short (IncompleteRead) is neither an OSError nor a ValueError, the two every caller reports.
        raise OSError(f"{type(exc).__name__}: {exc}") from exc


def _release(data: dict) -> Release:
    published = data.get("published_at")
    return Release(str(data["tag_name"]), datetime.fromisoformat(published.replace("Z", "+00:00")).date() if published else None)


def _semver(tag: str) -> tuple[int, int, int]:
    return tuple(map(int, SEMVER.match(tag).groups()))


def _stable_listing(repo: str) -> list[dict]:
    """The newest 50 releases that are published, not drafts or prereleases, and plain x.y.z."""
    listing = _github_json(f"repos/{repo}/releases?per_page=50")
    if not isinstance(listing, list):
        raise ValueError("expected a list of releases")
    return [r for r in listing if not r.get("draft") and not r.get("prerelease") and SEMVER.match(str(r.get("tag_name")))]


def github_stable(repo: str) -> list[Release]:
    """Every stable release among the newest 50, highest version first."""
    try:
        return [_release(r) for r in sorted(_stable_listing(repo), key=lambda r: _semver(r["tag_name"]), reverse=True)]
    except (OSError, ValueError, KeyError) as exc:
        raise VersionsError(f"{repo}: could not read the releases: {exc}") from exc


def newest_ready(pinned: str, releases: list[Release], today: date) -> Release | None:
    """The highest release past the pin that is MIN_RELEASE_AGE_DAYS old by today, if any."""
    pre = PRERELEASE.match(pinned)
    if not SEMVER.match(pinned) and not pre:
        return None
    def past(tag: str) -> bool:                     # the release a candidate precedes is past it, too
        return _semver(tag) >= tuple(map(int, pre.groups())) if pre else _semver(tag) > _semver(pinned)
    old_enough = [r for r in releases if SEMVER.match(r.tag) and past(r.tag) and r.published
                  and r.published + timedelta(days=MIN_RELEASE_AGE_DAYS) <= today]
    return max(old_enough, key=lambda r: _semver(r.tag), default=None)


def github_latest(repo: str) -> Release:
    """The newest stable release: the highest plain x.y.z among published, non-draft, non-prerelease releases.

    GitHub's `releases/latest` returns whatever the maintainers mark latest, and vLLM marks its release candidates
    (v0.33.0rc3), which neither compares with a pin nor is anything to adopt. The same call that lists the releases
    shows the stable ones. A repository with no plain x.y.z release falls back to `releases/latest`."""
    try:
        stable = _stable_listing(repo)
        if stable:
            return _release(max(stable, key=lambda r: _semver(r["tag_name"])))
        return _release(_github_json(f"repos/{repo}/releases/latest"))
    except (OSError, ValueError, KeyError) as exc:
        raise VersionsError(f"{repo}: could not read the latest release: {exc}") from exc


def github_release_body(repo: str, tag: str) -> str:
    """The release notes of one tag through the API."""
    try:
        return str(_github_json(f"repos/{repo}/releases/tags/{tag}").get("body") or "")
    except (OSError, ValueError) as exc:
        raise VersionsError(f"{repo} {tag}: could not read the release notes: {exc}") from exc


def node_image_listed(pins: dict[str, str], fetch_body: Callable[[str, str], str] | None = None) -> bool:
    """True when the pinned node image, digest included, is one the pinned kind release's notes list.

    kind builds node images per release and says to use them by digest; an image from another release can start
    and fail in ways that look like the router under test. The notes list every image as
    `kindest/node:<k8s>@sha256:<digest>`, so the check is that exact string. A pin without its digest is a substring
    of the listed reference and used to pass; it names no particular build, so it fails."""
    image = pins.get("KIND_NODE_IMAGE")
    if not image:
        raise VersionsError("deploy/versions.env has no KIND_NODE_IMAGE")
    if not re.fullmatch(r"[^@\s]+:[^@\s]+@sha256:[0-9a-f]{64}", image):
        return False
    fetch_body = fetch_body or github_release_body
    return re.search(re.escape(image) + r"(?![0-9a-f])", fetch_body(COMPONENTS["KIND_VERSION"], pins["KIND_VERSION"])) is not None


def report(pins: dict[str, str], fetch: Callable[[str], Release] | None = None,
           fetch_all: Callable[[str], list[Release]] | None = None, today: date | None = None) -> list[Row]:
    """One row per component. Only when the latest release is too new are the earlier ones listed, to find one
    that is old enough: one more API call, for the few pins that need it."""
    fetch = fetch or github_latest                  # looked up per call, so tests can patch github_latest
    fetch_all = fetch_all or github_stable
    today = today or date.today()
    missing = sorted(set(COMPONENTS) - set(pins))
    if missing:
        raise VersionsError(f"deploy/versions.env has no {', '.join(missing)}")
    rows = []
    for name, repo in COMPONENTS.items():
        row = Row(name, repo, pinned_version(pins[name]), fetch(repo))
        if row.too_new(today):
            row = Row(name, repo, row.pinned, row.latest, newest_ready(row.pinned, fetch_all(repo), today))
        rows.append(row)
    return rows


def markdown(rows: list[Row], today: date, node_image_ok: bool | None = None) -> str:
    behind = [r for r in rows if r.status != "current"]
    waiting = [r for r in behind if r.too_new(today) and r.ready is None]
    lines = [f"## Pinned versions: {len(behind)} of {len(rows)} behind upstream"
             + (f", {len(waiting)} of them too new to adopt yet" if waiting else ""), "",
             "| Component | Pinned | Latest release | Status |", "|---|---|---|---|"]
    for r in rows:
        status = r.status
        if status != "current" and r.latest.published:
            status += f"; published {r.latest.published}, " + (f"adoptable from {r.adoptable_on}" if r.too_new(today) else "adoptable")
            if r.too_new(today) and r.ready:
                status += f"; **{r.ready.tag}** (published {r.ready.published}) is adoptable now"
        lines.append(f"| {r.name} ([{r.repo}](https://github.com/{r.repo}/releases)) | {r.pinned} | {r.latest.tag} | {status} |")
    lines += ["", f"Releases are adopted once they are {MIN_RELEASE_AGE_DAYS} days old, so a broken or withdrawn release "
                  "has time to come to light first. The router's chart and endpoint-picker image move together: "
                  "ROUTER_VERSION, ROUTER_COMMIT and EPP_IMAGE are one bump."]
    lines += ["", "Not compared: " + "; ".join(f"{name} ({why})" for name, why in NOT_COMPARED.items()) + "."]
    if node_image_ok is not None:
        lines += ["", "Node image: " + ("listed, digest and all, in the pinned kind release's notes." if node_image_ok else
                  "**not among the images the pinned kind release's notes list**: it was built for another kind release.")]
    lines.append("")
    return "\n".join(lines)


def as_json(rows: list[Row], today: date, node_image_ok: bool | None = None) -> str:
    """One object per pin, for tooling that wants to act on the drift rather than read about it; the node image check
    rides along as a final object when it ran, so a tool reads one file for everything the report knows."""
    out = [{"name": r.name, "repo": r.repo, "pinned": r.pinned, "latest": r.latest.tag,
            "published": r.latest.published.isoformat() if r.latest.published else None,
            "status": r.status, "adoptable_on": r.adoptable_on.isoformat() if r.adoptable_on else None,
            "too_new": r.too_new(today), "adoptable_now": r.adoptable_now(today),
            "ready": r.ready.tag if r.ready else None,
            "ready_published": r.ready.published.isoformat() if r.ready and r.ready.published else None} for r in rows]
    if node_image_ok is not None:
        out.append({"name": "KIND_NODE_IMAGE", "check": "listed in the pinned kind release's notes", "ok": node_image_ok})
    return json.dumps(out, indent=2) + "\n"
