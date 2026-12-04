import logging
import os
import re
import threading
from functools import partial
from typing import TYPE_CHECKING

import sentry_sdk
from git import Repo
from git.exc import GitCommandError

from git_hg_sync.mapping import (
    SyncBranchOperation,
    SyncOperation,
    SyncTagOperation,
)
from git_hg_sync.retry import retry

if TYPE_CHECKING:
    import io
    from pathlib import Path

logger = logging.getLogger(__name__)

REQUEST_USER_ENV_VAR = "AUTOLAND_REQUEST_USER"

MANUAL_TAG_PUSH_DOC_URL = "https://mozilla-hub.atlassian.net/wiki/spaces/EW/pages/1592754924/Git-Hg-Sync+-+Manually+pushing+a+missing+tag+to+HgMO"


class RepoSyncError(Exception):
    """Base exception class for git to mercurial synchronization errors"""


class MercurialMetadataNotFoundError(RepoSyncError):
    """Raised when a commit is not found"""

    def __init__(self, operation: SyncTagOperation, destination_url: str) -> None:
        super().__init__(
            f"Commit {operation.source_commit} for tag {operation.tag} has no "
            f"Mercurial metadata for {destination_url}; it is likely not on a branch "
            "synced to that repository. Once it is, push the tag manually: "
            f"{MANUAL_TAG_PUSH_DOC_URL}"
        )
        self.operation = operation


class RepoSynchronizer:
    def __init__(
        self, clone_directory: Path, url: str, hg_intermediate_fetch: list[str]
    ) -> None:
        self._clone_directory = clone_directory
        self._src_remote = url
        self._hg_intermediate_fetch = hg_intermediate_fetch

    def get_clone_repo(self) -> Repo:
        """Get a GitPython Repo object pointing to a git clone of the source
        remote."""
        if self._clone_directory.exists():
            repo = Repo(self._clone_directory)
        else:
            repo = Repo.clone_from(
                self._src_remote,
                self._clone_directory,
                multi_options=[
                    '--config cinnabar.experiments="branch,tag,git_commit,merge"',
                ],
                allow_unsafe_options=True,
                bare=True,
            )

        return repo

    def _commit_has_mercurial_metadata(self, repo: Repo, git_commit: str) -> bool:
        return not all(char == "0" for char in self._git2hg(repo, git_commit))

    def fetch_all_from_remote(
        self,
        repo: Repo,
        remote: str,
        *,
        verbose: bool = False,
    ) -> None:
        if remote.startswith("hg::"):
            for ref in self._hg_intermediate_fetch:
                retry(
                    f"fetching intermediate ref {ref} from {remote}",
                    partial(
                        self._log_git_execute,
                        repo,
                        [
                            "git",
                            "-c",
                            "cinnabar.graft=true",
                            # With a clonebundle, the intermediate is not able to
                            # control which changesets it fetches precisely enough.
                            "-c",
                            "cinnabar.clonebundle=",
                            "cinnabar",
                            "fetch",
                            remote,
                            ref,
                        ],
                        verbose,
                    ),
                )

        def fetch() -> None:
            try:
                self._log_git_execute(
                    repo,
                    ["git", "-c", "cinnabar.graft=true", "fetch", "--tags", remote],
                    verbose,
                )
            except GitCommandError as exc:
                # can't fetch if repo is empty
                if "fatal: couldn't find remote ref HEAD" not in exc.stderr:
                    raise
                logger.info(f"Remote {remote} is empty, nothing to fetch")

        retry(f"fetching changes and tags from {remote}", fetch)

        if remote.startswith("hg::"):
            retry(
                f"fetching Hg tags with cinnabar from {remote}",
                lambda: self._log_git_execute(
                    repo, ["git", "cinnabar", "fetch", "--tags"], verbose
                ),
            )

    @staticmethod
    def _log_git_execute(repo: Repo, command: list[str], verbose: bool = False) -> None:
        proc = repo.git.execute(
            command,
            stdout_as_string=verbose,
            as_process=verbose,
        )
        if verbose:
            logger.info(f"Running `{' '.join(command)}` as PID {proc.pid}")

            stderr_lines: list[bytes] = []
            stdout_thread = threading.Thread(
                target=RepoSynchronizer._stream_output,
                args=(proc.stdout, f"{proc.pid}/STDOUT"),
            )
            stderr_thread = threading.Thread(
                target=RepoSynchronizer._stream_output,
                args=(proc.stderr, f"{proc.pid}/STDERR", stderr_lines),
            )
            stdout_thread.start()
            stderr_thread.start()
            stdout_thread.join()
            stderr_thread.join()

            # The stream has been consumed, so pass it on to be included in any
            # GitCommandError.
            proc.wait(stderr=b"".join(stderr_lines))

    @staticmethod
    def _stream_output(
        stream: io.BufferedReader, label: str, lines: list[bytes] | None = None
    ) -> None:
        for line in iter(stream.readline, b""):
            logger.info(f"{label}: {line.decode().strip()}")
            if lines is not None:
                lines.append(line)

    def sync(
        self,
        destination_url: str,
        operations: list[SyncOperation],
        request_user: str,
    ) -> None:
        logger.info(f"Syncing {operations} to {destination_url} ...")
        try:
            repo = self.get_clone_repo()
        except PermissionError as exc:
            raise PermissionError(
                f"Failed to create local clone from {destination_url}"
            ) from exc

        destination_remote = f"hg::{destination_url}"

        self._ensure_cinnabar_metadata(repo, destination_remote)

        # Get commits we want to send to destination repository
        commits_to_fetch = [operation.source_commit for operation in operations]
        retry(
            "fetching source commits",
            lambda: repo.git.fetch([self._src_remote, *commits_to_fetch]),
        )
        refs_to_push = []

        # Handle branch operations
        branch_ops: list[SyncBranchOperation] = [
            op for op in operations if isinstance(op, SyncBranchOperation)
        ]
        for branch_operation in branch_ops:
            try:
                refs_to_push.append(
                    f"{branch_operation.source_commit}:{self._cinnabar_branch(branch_operation.destination_branch)}"
                )
            except Exception as exc:
                raise RepoSyncError(branch_operation, exc) from exc

        os.environ[REQUEST_USER_ENV_VAR] = request_user
        os.environ["GIT_AUTHOR_EMAIL"] = request_user
        # We don't have the author name in the Pulse message, so we guess from the email
        # address.
        userinfo = request_user
        if "@" in userinfo:
            userinfo, _ = request_user.split("@")
        os.environ["GIT_AUTHOR_NAME"] = userinfo
        logger.debug(f"{REQUEST_USER_ENV_VAR} and GIT_AUTHOR_* set to {request_user}")

        # Handle tag operations
        tag_ops: list[SyncTagOperation] = [
            op for op in operations if isinstance(op, SyncTagOperation)
        ]

        for tag_operation in tag_ops:
            tag_branch = tag_operation.tags_destination_branch
            # If the destination branch is not present locally, but exists remotely, we
            # explicitly fetch it.
            local_branch_exists = repo.git.branch("-l", tag_branch)
            remote_branch_exists = retry(
                "checking if tag branch already exists remotely",
                partial(
                    repo.git.execute,
                    [
                        "git",
                        "ls-remote",
                        destination_remote,
                        self._cinnabar_branch(tag_branch),
                    ],
                    stdout_as_string=True,
                ),
            )

            if not local_branch_exists and remote_branch_exists:
                retry(
                    f"fetching existing tag branch from {destination_remote}",
                    # https://docs.python-guide.org/writing/gotchas/#late-binding-closures
                    partial(
                        repo.git.fetch,
                        [
                            "-f",
                            destination_remote,
                            f"{self._cinnabar_branch(tag_branch)}:{tag_branch}",
                        ],
                    ),
                )

        # Create tags

        # In bug 2012575, we ran into an issue where cinnabar's common-commit detection
        # logic hit an octopus merge that it didn't like once Hg metadata was populated.
        # We therefore need to rollback the metadata prior to pushing the new commits
        # for real, to avoid this issue, and we need to know where to roll it back to.
        rollback_candidate = None

        tag_branches_to_push = set()
        for tag_operation in tag_ops:
            if not self._commit_has_mercurial_metadata(
                repo, tag_operation.source_commit
            ):
                # Tagging can only be done on a commit that already has mercurial
                # metadata.
                #
                # Add mercurial metadata to new commits from synced branches. This
                # only needs doing once, and only if there are branches to push.
                if refs_to_push and rollback_candidate is None:
                    rollback_candidate = self._get_current_cinnabar_state(repo)
                    retry(
                        "adding mercurial metadata to new git commits for tagging",
                        lambda: repo.git.execute(
                            ["git"]
                            + ["-c", "cinnabar.data=force"]
                            + ["push"]
                            + ["--dry-run"]
                            + [destination_remote]
                            + refs_to_push,
                        ),
                    )

                # If the commit still has no metadata, it is not on any branch synced
                # to the destination, and retrying the message will never fix that.
                # Skip this tag rather than failing (and requeuing) the whole message.
                if not self._commit_has_mercurial_metadata(
                    repo, tag_operation.source_commit
                ):
                    exc = MercurialMetadataNotFoundError(tag_operation, destination_url)
                    sentry_sdk.capture_exception(exc)
                    logger.error(f"Skipping tag: {exc}")
                    continue

            hg_sha = self._git2hg(repo, tag_operation.source_commit)
            tag_message = f"No bug - Tagging {hg_sha} with {tag_operation.tag} {tag_operation.tag_message_suffix}"
            try:
                repo.git.cinnabar(
                    [
                        "tag",
                        "--message",
                        tag_message,
                        "--onto",
                        f"refs/heads/{tag_operation.tags_destination_branch}",
                        tag_operation.tag,
                        tag_operation.source_commit,
                    ],
                )
            except GitCommandError as exc:
                if re.search("ERROR tag .* already exists", exc.stderr):
                    logger.warning(
                        f"Tag {tag_operation.tag} already exists in Cinnabar, skipping for {destination_url}..."
                    )
                else:
                    raise RepoSyncError(tag_operation, exc) from exc
            except Exception as exc:
                raise RepoSyncError(tag_operation, exc) from exc

            tag_branches_to_push.add(tag_operation.tags_destination_branch)

        if rollback_candidate:
            logger.debug(
                "rolling back cinnabar metadata update for new commits before push"
            )
            self._rollback_cinnabar_state(repo, rollback_candidate)

        for tag_branch in tag_branches_to_push:
            refs_to_push.append(f"{tag_branch}:{self._cinnabar_branch(tag_branch)}")

        if not refs_to_push:
            logger.warning(
                "No explicit references to push resulted from processing this message."
            )
            return

        logger.debug(f"References to push: {refs_to_push}")

        for ref in refs_to_push:
            # Push commits, branches and tags to destination
            push_args = [destination_remote, ref]
            # Force-push the branch if it doesn't exist on the remote yet.
            # This is necessary to create new branches, more specifically for tags.
            if not retry(
                "checking if destination branch needs to be created",
                partial(
                    repo.git.execute,
                    ["git", "ls-remote", destination_remote, ref.split(":")[1]],
                    stdout_as_string=True,
                ),
            ):
                push_args = ["-f"] + push_args
            logger.debug(f"Push arguments: {push_args}")
            retry(
                f"pushing ref {ref} to destination {destination_url}",
                partial(repo.git.push, push_args),
            )

    def _ensure_cinnabar_metadata(self, repo: Repo, destination_remote: str) -> None:
        """Ensure we have all commits from destination repository.

        This sets up the correct cinnabar hg2git/git2hg mappings (including
        cinnabar.graft support).
        """

        # This is needed only on first initialisation of the repository, as subsequent
        # pushes update the metadata locally.
        if repo.git.execute(
            ["git", "rev-parse", "--revs-only", "refs/cinnabar/metadata"]
        ):
            logger.debug("Cinnabar metadata already present, not updating")
            return

        self.fetch_all_from_remote(repo, destination_remote)

    def _git2hg(self, repo: Repo, git_commit: str) -> str:
        return repo.git.cinnabar(["git2hg", git_commit]).strip()

    def _get_current_cinnabar_state(self, repo: Repo) -> str:
        candidates: str = repo.git.cinnabar(["rollback", "--candidates"]).strip()
        return candidates.split(maxsplit=1)[0]

    def _rollback_cinnabar_state(self, repo: Repo, rollback_candidate: str) -> None:
        repo.git.cinnabar(["rollback", rollback_candidate])

    def _cinnabar_branch(self, branch: str) -> str:
        return f"refs/heads/branches/{branch}/tip"
