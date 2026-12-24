"""The parent poll: has any image's final FROM moved since its published build?

check asks it with no credential, so it reads only what a registry serves anyone; a
parent on a registry that serves nobody without a login (LOGIN_ONLY) is left to the
image job, which holds that login. check then plans `image` with `poll`, and image
asks again with its own auth file: when nothing moved, it hands on UNCHANGED, which
boot and promote take as nothing to do (a2610). The check job stays secret-free.
A parent pinned by digest (`name@sha256:...` or `name:tag@sha256:...`) is its own
answer: the pin is compared with the published label and the registry is not asked.
A published :latest that inspects but carries no base.digest label (built before the
image job stamped one, or by hand) has moved: the rebuild stamps it (a2657). An
inspect that fails or does not answer JSON is still a 2.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

from sdlc_jobs._core import (
    DIGEST,
    Image,
    Tools,
    build_arg_map,
    cannot,
    final_base,
    must,
    plan,
    step,
)

BASE_LABEL = "org.opencontainers.image.base.digest"  # what the image job stamps on a build
LOGIN_ONLY = ("registry.redhat.io",)  # refuses an anonymous `skopeo inspect`
POLL = "poll"  # check's plan key: image compares the parents before it builds
UNCHANGED = "unchanged"  # image's result key: it compared them and nothing moved


def parent_moved(
    tools: Tools, root: Path, imgs: list[Image], auth: Path | None = None
) -> bool | None:
    """True when any image's parent moved; None when none moved that could be read
    without a login and one could not, which only `auth` can answer.

    One moved rebuilds them all: the image job builds every image, siblings in order,
    so a moved base cascades into what is built FROM it. Unreadable on either side is
    a 2: a poll that guessed "unchanged" would never rebuild.
    """
    deferred = False
    for img in imgs:
        now = moved(tools, root, img, auth)
        if now:
            return True
        deferred |= now is None
    return None if deferred else False


def base_of(root: Path, img: Image) -> str | None:
    """The registry image img's final FROM names; None for none, or no Containerfile."""
    name = img.containerfile or containerfile(root)
    if name is None:
        return None
    text = (root / name).read_text(encoding="utf-8", errors="replace")
    return final_base(text, build_arg_map(img.settings))


def moved(tools: Tools, root: Path, img: Image, auth: Path | None = None) -> bool | None:
    base = base_of(root, img)
    if base is None:
        return False
    login = ["--authfile", str(auth)] if auth is not None else []
    now = parent_now(tools, img, base, login)
    if now is None:
        return None
    was = built_on(tools, f"{img.ref}:latest", login)
    return was is None or was != now


def parent_now(tools: Tools, img: Image, base: str, login: list[str]) -> str | None:
    """The digest base names now; None for a login-only tag read without a login."""
    pin = base.partition("@")[2]
    if pin:
        # A digest pin is the parent: it moves only when the Containerfile does, so the
        # pin is compared as written, with no registry call for it and no login. skopeo
        # refuses `name:tag@sha256:...` besides (a2649); the image job stamps this digest.
        if not DIGEST.fullmatch(pin):
            cannot(f"{img.name}'s parent {base} is pinned to {pin!r}, not a sha256 digest")
        step(f"poll: {img.name} on {base}, pinned")
        return pin
    if not login and base.partition("/")[0] in LOGIN_ONLY:
        step(f"poll: {img.name} on {base}, which needs a login: the image job compares it")
        return None
    step(f"poll: {img.name} on {base}")
    argv = ["skopeo", "inspect", *login, "--format", "{{.Digest}}", f"docker://{base}"]
    return must(tools, argv).strip()


def built_on(tools: Tools, published: str, login: list[str]) -> str | None:
    """The parent digest the published image says it was built on; None when it inspects
    but carries no label, which only a rebuild can stamp. Unreadable is a 2."""
    raw = must(tools, ["skopeo", "inspect", *login, f"docker://{published}"])
    try:
        doc = json.loads(raw)
    except ValueError as exc:
        cannot(f"{published} did not inspect as JSON: {exc}")
    labels = doc.get("Labels") if isinstance(doc, dict) else None
    if not isinstance(doc, dict) or not isinstance(labels, dict | None):
        cannot(f"{published} did not inspect as an image with labels: {raw[:200]!r}")
    label = (labels or {}).get(BASE_LABEL)  # skopeo answers "Labels": null for none
    if not label:
        step(f"poll: {published} has no {BASE_LABEL} label: rebuilding to stamp it")
        return None
    return str(label)


def containerfile(root: Path) -> str | None:
    """The root Containerfile or Dockerfile, Containerfile first."""
    return next((f for f in ("Containerfile", "Dockerfile") if (root / f).is_file()), None)


def unchanged(event_name: str, env: Mapping[str, str], *, planned: bool) -> bool:
    """Did image hand on UNCHANGED, so this job has nothing to do?

    Only a scheduled poll may: anywhere else it is a 2. `planned` jobs (promote) also
    find `poll` in check's plan; boot has none, and doing nothing is its safe side.
    """
    try:
        doc = json.loads(env.get("SDLC_IMAGE_RESULT") or "")
    except ValueError:
        return False  # the job's own reader says why
    if not isinstance(doc, dict) or UNCHANGED not in doc:
        return False
    if (
        doc != {UNCHANGED: True}
        or event_name != "schedule"
        or (planned and not plan(env).get(POLL))
    ):
        cannot(f"image's result {doc!r} is unchanged outside a scheduled parent poll")
    print("poll: no parent moved since the published build; nothing to do", flush=True)
    return True
