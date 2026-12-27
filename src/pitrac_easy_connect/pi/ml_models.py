"""The two trained models PiTrac needs, and why they are handled separately.

PiTrac itself is GPL-2.0. The models are not: `LICENSE.MODEL.md` in the PiTrac
repository puts them under a separate proprietary agreement that forbids
redistributing them, transferring them to anyone else, or using them in a
commercial product without written permission from PiTracLM.

Two consequences shape this module.

**They must come off before an enclosure changes hands.** The licence is
non-transferable, so handing on a machine with the models on it is a breach even
between two hobbyists. Whoever receives it has to obtain their own copy, under
their own acceptance of the terms.

**Removing the installed copy is not enough.** A Pi that has had PiTrac built on
it carries the models three times over: installed under ``/etc/pitrac/models``,
in the working tree of the source clone, and inside that clone's git history.
Deleting the first two leaves the third recoverable with one command, which is
why this removes the clone outright rather than tidying files inside it.

This module downloads the models, and only ever from PiTracLM, and only after
the owner of the machine has been shown the current agreement and accepted it.
That is the point: the licence is granted to whoever accepts it, so the person
who ends up holding it is the owner rather than whoever assembled the machine.

What that does *not* do is make selling one lawful. It cures redistribution,
not the separate clause forbidding commercial use without written permission.
"""

import hashlib
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .pitrac_api import TESTED_COMMIT

#: Where PiTrac's installer puts the models for the launch monitor to load.
INSTALLED_DIR = Path(os.environ.get("PITRAC_MODELS_DIR", "/etc/pitrac/models"))

#: The model directories PiTrac expects to find, by name.
MODEL_NAMES = ("yolo26-ball-detector", "spin-predictor")

#: Where the models sit inside a clone of the PiTrac repository.
REPO_MODELS_SUBPATH = Path("Software/LMSourceCode/ml_assets")

#: Where clones from before October 2026 kept them.
OLD_REPO_MODELS_SUBPATH = Path("Software/LMSourceCode/ml_models")

#: Places a PiTrac clone is normally found. Searched in order.
REPO_CANDIDATES = ("~/PiTrac", "~/pitrac", "/opt/PiTrac", "/usr/src/PiTrac")

#: The two files PiTrac's own installer copies for each model.
MODEL_FILES = ("best.ncnn.param", "best.ncnn.bin")

#: Where the models come from. PiTracLM's own repository and nowhere else —
#: serving a copy of these from anywhere of ours would be redistribution, which
#: their licence forbids outright. The download goes straight from them to the
#: person who accepted their terms.
#:
#: From the revision this release was tested with, not whatever is newest: a
#: model has to match the PiTrac that loads it, and this path has moved before.
SOURCE_BASE = (
    "https://raw.githubusercontent.com/PiTracLM/PiTrac/{}/{}".format(
        TESTED_COMMIT, REPO_MODELS_SUBPATH.as_posix()
    )
)

#: Their licence, shown before anything is fetched. Read live rather than
#: bundled, so what somebody agrees to is the current text and not a stale copy.
LICENCE_URL = "https://raw.githubusercontent.com/PiTracLM/PiTrac/main/LICENSE.MODEL.md"
LICENCE_PAGE = "https://github.com/PiTracLM/PiTrac/blob/main/LICENSE.MODEL.md"

#: A model file that arrives far outside this range is a proxy error page or a
#: truncated transfer rather than a model.
MIN_FILE_BYTES = 512
MAX_FILE_BYTES = 200 * 1024 * 1024


def find_repo(candidates=REPO_CANDIDATES, home: Optional[str] = None) -> Optional[Path]:
    """The PiTrac source clone, if this Pi has one."""

    for candidate in candidates:
        path = Path(candidate)
        if home and candidate.startswith("~"):
            path = Path(home) / candidate[2:]
        else:
            path = path.expanduser()
        if _repo_models(path) or (path / ".git").exists():
            return path
    return None


def _repo_models(repo: Path) -> List[Path]:
    """Every place in a clone that holds models, old layout or new."""

    return [
        repo / subpath
        for subpath in (REPO_MODELS_SUBPATH, OLD_REPO_MODELS_SUBPATH)
        if (repo / subpath).exists()
    ]


def _files_under(directory: Path) -> List[Path]:
    if not directory.is_dir():
        return []
    try:
        return sorted(path for path in directory.rglob("*") if path.is_file())
    except FileNotFoundError:
        # Removed while it was being counted (a transfer, or someone deleting
        # it). Windows removes a tree a piece at a time, so its walk can meet
        # a folder that has just gone; seen in the release build's tests as
        # "could not be checked" where the answer was "not installed".
        return []


def installed_files(installed_dir: Path = INSTALLED_DIR) -> Dict[str, int]:
    """How many files are present for each model, without touching anything else."""

    return {name: len(_files_under(installed_dir / name)) for name in MODEL_NAMES}


def status(
    installed_dir: Path = INSTALLED_DIR,
    repo: Optional[Path] = None,
    home: Optional[str] = None,
) -> Dict[str, Any]:
    """Where copies of the models exist on this machine.

    Reported so the owner can see what a transfer would have to remove, and so
    the self-test can say plainly when PiTrac cannot measure a ball because the
    models are absent.
    """

    repo = repo if repo is not None else find_repo(home=home)
    installed = installed_files(installed_dir)
    return {
        "installed": all(count > 0 for count in installed.values()),
        "installedDir": str(installed_dir),
        "installedFiles": installed,
        "repo": str(repo) if repo else "",
        "repoCopy": bool(repo and any(_files_under(path) for path in _repo_models(repo))),
        "repoHistory": bool(repo and (repo / ".git").is_dir()),
    }


def remove(
    installed_dir: Path = INSTALLED_DIR,
    repo: Optional[Path] = None,
    home: Optional[str] = None,
    drop_repo: bool = True,
) -> Dict[str, Any]:
    """Take every copy of the models off this machine.

    ``drop_repo`` removes the whole source clone rather than the model files
    inside it. That is deliberate: the models are in the clone's history, so
    deleting only the working copy leaves them one ``git checkout`` away. The
    clone is not needed to run PiTrac — the built software lives elsewhere —
    and the next owner can clone it again and accept the model licence
    themselves.
    """

    repo = repo if repo is not None else find_repo(home=home)
    removed: List[str] = []

    for name in MODEL_NAMES:
        target = installed_dir / name
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
            removed.append(str(target))

    if repo and drop_repo and repo.exists():
        shutil.rmtree(repo, ignore_errors=True)
        removed.append(str(repo))
    elif repo:
        for models in _repo_models(repo):
            shutil.rmtree(models, ignore_errors=True)
            removed.append(str(models))

    after = status(installed_dir=installed_dir, repo=None, home=home)
    return {
        "removed": removed,
        "clear": not after["installed"] and not after["repoCopy"] and not after["repoHistory"],
        "remaining": after,
    }


# --- Obtaining them, which is the owner's decision and not ours -------------


def licence_text(timeout: float = 15.0) -> Dict[str, Any]:
    """PiTracLM's current model licence, for the owner to read before deciding."""

    import urllib.request

    try:
        with urllib.request.urlopen(LICENCE_URL, timeout=timeout) as response:
            return {"text": response.read().decode("utf-8", "replace"), "url": LICENCE_PAGE}
    except Exception as exc:
        # Never block on this; the page still links out to the same document.
        return {"text": "", "url": LICENCE_PAGE, "error": str(exc)}


def _download(url: str, destination: Path, timeout: float) -> str:
    import urllib.request

    request = urllib.request.Request(url, headers={"User-Agent": "PiTrac-Easy-Connect"})
    digest = hashlib.sha256()
    written = 0
    with urllib.request.urlopen(request, timeout=timeout) as response:
        with open(destination, "wb") as handle:
            while True:
                chunk = response.read(64 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > MAX_FILE_BYTES:
                    raise ValueError("{} is larger than expected".format(url))
                digest.update(chunk)
                handle.write(chunk)
    if written < MIN_FILE_BYTES:
        raise ValueError("{} returned {} bytes, which is too small".format(url, written))
    return digest.hexdigest()


def install_from_source(
    installed_dir: Path = INSTALLED_DIR,
    source_base: str = SOURCE_BASE,
    owner: Optional[tuple] = None,
    timeout: float = 120.0,
    progress: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """Fetch the models from PiTracLM and install them where PiTrac looks.

    The caller is responsible for having obtained the owner's agreement to
    PiTracLM's terms first: this function performs the download, it does not
    decide that the download should happen. That distinction is the whole point
    — the person at the machine is the one taking a licence, not us.

    Everything lands in a temporary directory first, so a failure halfway
    through leaves the previous state rather than half a model.
    """

    note = progress or (lambda _message: None)
    staged = Path(tempfile.mkdtemp(prefix="pitrac-models-"))
    hashes: Dict[str, str] = {}
    try:
        for name in MODEL_NAMES:
            (staged / name).mkdir(parents=True, exist_ok=True)
            for filename in MODEL_FILES:
                url = "{}/{}/{}".format(source_base.rstrip("/"), name, filename)
                note("Downloading {}/{}".format(name, filename))
                hashes["{}/{}".format(name, filename)] = _download(
                    url, staged / name / filename, timeout
                )

        # Both models go in together or neither does. Deleting each existing
        # model before moving its replacement meant a failure on the second
        # left the first replaced and the second gone -- the opposite of what
        # the docstring above promises.
        installed_dir.mkdir(parents=True, exist_ok=True)
        kept = {}
        placed = []
        try:
            for name in MODEL_NAMES:
                target = installed_dir / name
                if target.exists():
                    aside = installed_dir / (name + ".previous")
                    shutil.rmtree(aside, ignore_errors=True)
                    os.replace(target, aside)
                    kept[name] = aside
                shutil.move(str(staged / name), str(target))
                placed.append(target)
        except Exception:
            # Undo everything this attempt did. Only restoring what had a
            # previous copy left the first model of a *fresh* install sitting
            # there on its own, which is a machine that half works.
            for target in placed:
                shutil.rmtree(target, ignore_errors=True)
            for name, aside in kept.items():
                target = installed_dir / name
                shutil.rmtree(target, ignore_errors=True)
                try:
                    os.replace(aside, target)
                except OSError:
                    pass
            raise
        for aside in kept.values():
            shutil.rmtree(aside, ignore_errors=True)

        _apply_ownership(installed_dir, owner)
        note("Installed")
        return {
            "installed": True,
            "installedDir": str(installed_dir),
            "files": hashes,
            "source": source_base,
        }
    finally:
        shutil.rmtree(staged, ignore_errors=True)


def _apply_ownership(installed_dir: Path, owner: Optional[tuple]) -> None:
    """Match what PiTrac's own installer leaves behind.

    Easy-Connect runs as root, so without this the launch monitor — which does
    not — could find the files unreadable.
    """

    for path in [installed_dir] + list(installed_dir.rglob("*")):
        try:
            os.chmod(path, 0o755 if path.is_dir() else 0o644)
        except OSError:
            pass
        if owner and hasattr(os, "chown"):
            try:
                os.chown(path, owner[0], owner[1])
            except OSError:
                pass
