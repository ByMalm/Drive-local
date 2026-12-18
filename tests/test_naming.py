import pytest

from wallpapers_drive.naming import NamingScheme


def test_default_template_formats_lowercase_suffix_and_padding():
    scheme = NamingScheme()
    assert scheme.format(1, ".PNG") == "01-Wallpaper.png"
    assert scheme.format(12, ".jpg") == "12-Wallpaper.jpg"


def test_parse_index_recognizes_matching_names():
    scheme = NamingScheme()
    assert scheme.parse_index("01-Wallpaper.png") == 1
    assert scheme.parse_index("10-Wallpaper.jpg") == 10
    assert scheme.parse_index("Wallpaper.jpg") is None
    assert scheme.parse_index("01-Wallpaper.final.png") is None


def test_max_index_ignores_non_matching_names():
    scheme = NamingScheme()
    names = ["notes.txt", "03-Wallpaper.png", "07-Wallpaper.jpg", "10-other.png"]
    assert scheme.max_index(names) == 7
    assert scheme.max_index(["a", "b"]) == 0


def test_custom_template_is_supported():
    scheme = NamingScheme("Wallpaper-{index:03d}{suffix}")
    assert scheme.format(5, ".jpeg") == "Wallpaper-005.jpeg"
    assert scheme.parse_index("Wallpaper-005.jpeg") == 5
    assert scheme.parse_index("05-Wallpaper.jpeg") is None


def test_template_without_index_placeholder_is_rejected():
    with pytest.raises(ValueError):
        NamingScheme("Wallpaper{suffix}")


def test_template_with_unknown_placeholder_is_rejected():
    with pytest.raises(ValueError):
        NamingScheme("{index:02d}-{unknown}{suffix}")
