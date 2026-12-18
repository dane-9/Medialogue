"""Files named like Show.S08.20.Title, whose episode number has no E."""

from app.parser import parse_release
from app.services.shows import _numbers_without_e


def numbers(*names):
    return _numbers_without_e({f"{name}.mkv": parse_release(name) for name in names})


def test_files_numbered_without_an_e_are_read_when_the_folder_agrees():
    pack = "Supernatural.S08.1080p.DTS-HD.MA.5.1.AVC.REMUX-FraMeSToR/"
    tail = ".1080p.DTS-HD.MA.5.1.AVC.REMUX-FraMeSToR"
    files = {f"{pack}Supernatural.S08.{number}.{title}{tail}.mkv": parse_release(f"Supernatural.S08.{number}.{title}{tail}")
             for number, title in (("20", "Pac-Man.Fever"), ("21", "The.Great.Escapist"), ("22", "Clip.Show"))}
    assert list(_numbers_without_e(files).values()) == [20, 21, 22]


def test_a_number_in_a_title_is_not_an_episode():
    assert numbers("Show.S01.24.Hours.1080p.WEB-DL-GRP") == {}
    assert numbers("Show.S01.24.Hours.1080p.WEB-DL-GRP", "Show.S01.24.Hours.2160p.WEB-DL-GRP") == {}
    assert numbers("Show.S01.1080p.WEB-DL-GRP", "Show.S01.2160p.WEB-DL-GRP", "Show.S01.10bit.x265-GRP") == {}
    assert numbers("Show.S01E01.24.Hours-GRP", "Show.S01E02.25.Hours-GRP") == {}
