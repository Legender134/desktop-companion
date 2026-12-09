from __future__ import annotations

from pathlib import Path
import stat
from types import SimpleNamespace

from shiyi_desktop_pet.music_pack import UserMusicLibrary


def test_remove_track_preserves_other_imports(tmp_path):
    first = tmp_path / "first.wav"
    second = tmp_path / "second.ogg"
    first.write_bytes(b"first track")
    second.write_bytes(b"second track")
    library = UserMusicLibrary(tmp_path / "music")
    removed, remaining = library.import_files("shiyi", "normal", [first, second])

    assert library.remove_track("shiyi", "normal", removed.id)
    assert not removed.file.exists()
    assert remaining.file.read_bytes() == b"second track"
    assert library.list_tracks("shiyi", "normal") == (remaining,)
    assert not library.remove_track("shiyi", "normal", removed.id)


def test_remove_track_preserves_reparse_point(tmp_path, monkeypatch):
    source = tmp_path / "song.wav"
    source.write_bytes(b"track")
    library = UserMusicLibrary(tmp_path / "music")
    [track] = library.import_files("shiyi", "normal", [source])
    original_lstat = Path.lstat

    def lstat(path):
        info = original_lstat(path)
        if path == track.file:
            return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        return info

    monkeypatch.setattr(Path, "lstat", lstat)
    library.remove_track("shiyi", "normal", track.id)
    assert track.file.read_bytes() == b"track"
