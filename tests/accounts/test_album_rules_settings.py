from immich_gphotos.accounts.build import _merged_settings, album_rules_to_json, validated_album_rules
from immich_gphotos.config import AlbumRule, AlbumRules

RULE = {
    "id": "r1",
    "name": "Family",
    "enabled": True,
    "immich_album_ids": ["alb"],
    "tag_ids": [],
    "combine": "any",
    "target": "gp-1",
}


def test_old_row_albums_enabled_true_migrates_to_the_mirror_rule_on():
    settings = _merged_settings("", {"albums_enabled": True})
    assert settings.album_rules == AlbumRules(mirror_immich_albums=True)
    assert settings.albums_enabled is True


def test_old_row_albums_enabled_false_migrates_to_the_mirror_rule_off():
    settings = _merged_settings("", {"albums_enabled": False})
    assert settings.album_rules == AlbumRules(mirror_immich_albums=False)
    assert settings.albums_enabled is False


def test_a_fresh_database_keeps_the_old_default_of_mirroring():
    assert _merged_settings("", None).album_rules.mirror_immich_albums is True


def test_album_rules_win_over_the_legacy_flag_and_round_trip():
    stored = {
        "albums_enabled": True,
        "album_rules": {"mirror_immich_albums": False, "default_target": "gp-d", "rules": [RULE]},
    }
    settings = _merged_settings("", stored)
    assert settings.albums_enabled is False
    assert settings.album_rules.default_target == "gp-d"
    assert settings.album_rules.rules == (AlbumRule("r1", "Family", "gp-1", True, frozenset({"alb"})),)
    assert validated_album_rules(album_rules_to_json(settings.album_rules)) == settings.album_rules


def test_malformed_album_rules_are_ignored():
    for bad in ("x", 3, [], {"mirror_immich_albums": "yes"}, {"rules": "nope"}):
        assert _merged_settings("", {"album_rules": bad, "albums_enabled": False}).album_rules == AlbumRules(
            mirror_immich_albums=False
        )


def test_a_malformed_rule_is_dropped_without_discarding_the_others():
    rules = validated_album_rules(
        {
            "rules": [
                RULE,
                {**RULE, "id": "no-source", "immich_album_ids": [], "tag_ids": []},
                {**RULE, "id": "no-target", "target": ""},
                {**RULE, "id": "r1"},  # duplicate id
                "junk",
            ]
        }
    )
    assert [r.id for r in rules.rules] == ["r1"]
