from datetime import UTC, datetime

from stakeout_perception.chat.model import ChatMessage
from stakeout_perception.chat.twitch import channel_of, parse_line, parse_message, unescape_tag

PRIVMSG = (
    "@badge-info=;color=#FF0000;emotes=25:0-4,12-16/1902:6-10;id=abc-1;"
    "tmi-sent-ts=1765281607250;user-id=4242 "
    ":someone!someone@someone.tmi.twitch.tv PRIVMSG #chan :Kappa Keepo Kappa"
)


def test_a_line_splits_into_tags_prefix_command_and_params() -> None:
    line = parse_line(PRIVMSG)
    assert line.command == "PRIVMSG"
    assert line.prefix == "someone!someone@someone.tmi.twitch.tv"
    assert line.params == ["#chan", "Kappa Keepo Kappa"]
    assert line.tags["id"] == "abc-1"
    assert line.tags["badge-info"] == ""


def test_a_line_without_tags_or_prefix_parses() -> None:
    line = parse_line("PING :tmi.twitch.tv")
    assert (line.command, line.params, line.tags, line.prefix) == (
        "PING",
        ["tmi.twitch.tv"],
        {},
        None,
    )


def test_a_line_with_a_prefix_and_no_tags_parses() -> None:
    line = parse_line(":tmi.twitch.tv 001 justinfan1 :Welcome, GLHF!")
    assert (line.command, line.params) == ("001", ["justinfan1", "Welcome, GLHF!"])


def test_escaped_tag_values_are_unescaped() -> None:
    assert unescape_tag(r"a\:b\sc\\d\re\nf") == "a;b c\\d\re\nf"
    assert unescape_tag("trailing\\") == "trailing"
    line = parse_line(r"@display-name=A\sB;flags=\:x :n!n@n PRIVMSG #c :hi")
    assert line.tags == {"display-name": "A B", "flags": ";x"}


def test_a_tag_without_a_value_is_empty() -> None:
    assert parse_line("@a;b=1 PING :x").tags == {"a": "", "b": "1"}


def test_a_privmsg_becomes_a_chat_message_with_each_emote_occurrence() -> None:
    message = parse_message(parse_line(PRIVMSG))
    assert message == ChatMessage(
        id="abc-1",
        sent_at=datetime(2025, 12, 9, 12, 0, 7, 250000, tzinfo=UTC),
        author="4242",
        text="Kappa Keepo Kappa",
        emotes=("Kappa", "Keepo", "Kappa"),
    )


def test_emotes_are_ordered_by_position_not_by_id() -> None:
    line = parse_line(
        "@emotes=9:7-8/1:0-1;id=m;tmi-sent-ts=1000;user-id=1 :n!n@n PRIVMSG #c ::) abc <3"
    )
    message = parse_message(line)
    assert message is not None
    assert message.emotes == (":)", "<3")


def test_emote_positions_count_code_points_not_bytes() -> None:
    line = parse_line(
        "@emotes=25:3-7;id=m;tmi-sent-ts=1000;user-id=1 :n!n@n PRIVMSG #c :🔥🔥 Kappa"
    )
    message = parse_message(line)
    assert message is not None
    assert message.emotes == ("Kappa",)


def test_an_action_message_is_unwrapped_before_positions_apply() -> None:
    line = parse_line(
        "@emotes=25:0-4;id=m;tmi-sent-ts=1000;user-id=1 :n!n@n PRIVMSG #c :\x01ACTION Kappa\x01"
    )
    message = parse_message(line)
    assert message is not None
    assert (message.text, message.emotes) == ("Kappa", ("Kappa",))


def test_a_privmsg_without_emotes_has_none() -> None:
    line = parse_line("@emotes=;id=m;tmi-sent-ts=1000;user-id=1 :n!n@n PRIVMSG #c :hello")
    message = parse_message(line)
    assert message is not None
    assert message.emotes == ()


def test_malformed_emote_ranges_are_skipped() -> None:
    line = parse_line(
        "@emotes=25:x-y,99-120/5:0-1;id=m;tmi-sent-ts=1000;user-id=1 :n!n@n PRIVMSG #c :ab cd"
    )
    message = parse_message(line)
    assert message is not None
    assert message.emotes == ("ab",)


def test_a_privmsg_without_a_user_id_falls_back_to_the_nick() -> None:
    line = parse_line("@id=m;tmi-sent-ts=1000 :bob!bob@bob.tmi.twitch.tv PRIVMSG #c :hi")
    message = parse_message(line)
    assert message is not None
    assert message.author == "bob"


def test_other_commands_are_not_messages() -> None:
    assert parse_message(parse_line("@id=m :tmi.twitch.tv USERNOTICE #c :sub")) is None
    assert parse_message(parse_line("@id=m :tmi.twitch.tv CLEARMSG #c :gone")) is None


def test_a_privmsg_without_an_id_is_not_a_message() -> None:
    assert parse_message(parse_line("@tmi-sent-ts=1000 :n!n@n PRIVMSG #c :hi")) is None


def test_the_channel_comes_from_the_stream_id() -> None:
    assert channel_of("twitch:shroud/315123456") == "shroud"
    assert channel_of("twitch:shroud") == "shroud"
