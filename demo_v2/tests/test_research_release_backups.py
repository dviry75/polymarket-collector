"""Separate-volume backup selection must fail closed, never fall back."""
from pathlib import Path
from types import SimpleNamespace
import pytest
from demo_v2.deploy import update_release as updater


def test_research_backups_require_mounted_separate_private_directory(monkeypatch,tmp_path):
    directory=tmp_path/'deployment-backups';directory.mkdir(mode=0o700)
    monkeypatch.setattr(updater,'RESEARCH_BACKUPS',directory)
    monkeypatch.setattr(updater.os.path,'ismount',lambda p:False)
    with pytest.raises(RuntimeError,match='unavailable'):
        updater.backup_directory(True)


def test_research_backup_symlink_is_rejected(monkeypatch,tmp_path):
    directory=tmp_path/'deployment-backups';directory.symlink_to(tmp_path,target_is_directory=True)
    monkeypatch.setattr(updater,'RESEARCH_BACKUPS',directory)
    monkeypatch.setattr(updater.os.path,'ismount',lambda p:True)
    with pytest.raises(RuntimeError):updater.backup_directory(True)


def test_default_backup_location_remains_the_existing_private_path():
    assert updater.backup_directory(False)==Path('/var/backups/polymarket-demo-v2')
