"""Same-volume production moves against the exact v2 catalog schema."""
from contextlib import closing
from dataclasses import replace
from pathlib import Path

from library_manager import guarded_operation_checkpoint_v2 as v2
from library_manager import studio_move_v2 as checkpoint_backup
from library_manager.managed_file_move import (
    ManagedFileMoveError,
    ManagedFileMoveExecutor,
    _database_target,
    _open_readonly,
)


BACKUP_POLICY = replace(
    checkpoint_backup.BACKUP_POLICY,
    temporary_prefix=".managed_move_",
    published_prefix="managed_move_before_",
)


class ProductionV2MoveExecutor(ManagedFileMoveExecutor):
    """Retain the CLI's same-volume protocol with a v2 backup receipt."""

    def __init__(self, backup_directory: Path, **kwargs):
        super().__init__(**kwargs)
        self.backup_directory = backup_directory
        self._backup = None
        self._initial_generation = None

    def _checkpoint_module(self, conn):
        return v2

    @staticmethod
    def _require_production(path, profile):
        if profile != "production" or not _database_target(Path(path), profile)["profile_database_match"]:
            raise ManagedFileMoveError("target_profile_mismatch")

    def _descriptor(self, db_path, manifest, config, options, **kwargs):
        self._require_production(db_path, options["profile"])
        descriptor, checkpoint = super()._descriptor(db_path, manifest, config, options, **kwargs)
        with closing(_open_readonly(db_path)) as conn:
            guards = checkpoint_backup.v2_guards(conn)
        if self._initial_generation is not None:
            guards["generation"] = self._initial_generation
        try:
            parent = checkpoint_backup.backup_engine(config, BACKUP_POLICY).validate_destination(
                db_path, self.backup_directory
            )
        except checkpoint_backup.VerifiedSQLiteBackupError as exc:
            raise ManagedFileMoveError(exc.classification) from exc
        descriptor["v2_backup_authorization"] = {"guards": guards, "parent": parent}
        return descriptor, checkpoint

    def _initialize_move_operation(self, conn, request, descriptor, config, **kwargs):
        self._backup = checkpoint_backup.initialize_v2(
            conn, request, descriptor, config, self.backup_directory, policy=BACKUP_POLICY, **kwargs
        )
        self._initial_generation = descriptor["v2_backup_authorization"]["guards"]["generation"]

    def _resume_move_operation(self, conn, request, authorized, deadline):
        operation, self._backup = checkpoint_backup.verify_resume(
            conn, request, authorized, self.backup_directory, deadline, policy=BACKUP_POLICY
        )
        self._initial_generation = self._backup["generation"]
        return operation

    def _check_operation_state(self, conn, operation_id):
        if self._initial_generation is None:
            raise ManagedFileMoveError("v2_backup_authorization_missing")
        checkpoint_backup.check_operation_generation(conn, operation_id, self._initial_generation)

    def _run_with_backup(self, request, run):
        self._backup = self._initial_generation = None
        try:
            self._require_production(request.database_path, request.profile)
        except ManagedFileMoveError as exc:
            return self._result("blocked", failure_classification=exc.classification)
        try:
            result = run(request)
            if self._backup is not None:
                result.update(backup=self._backup, backup_created=request.apply)
            return result
        finally:
            self._backup = self._initial_generation = None

    def apply(self, request):
        return self._run_with_backup(request, super().apply)

    def resume(self, request):
        return self._run_with_backup(request, super().resume)
