from incanta.voice.dictation import START_RE, DictationSession, Op, parse_dictation


class FakeInput:
    def __init__(self):
        self.log = []

    def type_text(self, text):
        self.log.append(("type", text))

    def key(self, combo):
        self.log.append(("key", combo))


def test_parse_inline_commands():
    assert parse_dictation("hello world period new line how are you question mark") == [
        Op("type", "hello world."), Op("key", "Return"), Op("type", "how are you?"),
    ]


def test_whisper_punctuation_not_doubled():
    assert parse_dictation("Hello, comma, world.") == [Op("type", "Hello, world.")]


def test_undo_and_stop():
    assert parse_dictation("Scratch that.") == [Op("undo")]
    assert parse_dictation("Delete that") == [Op("undo")]
    assert parse_dictation("that's all. Stop dictation.") == [Op("type", "that's all"), Op("stop")]


def test_session_types_and_undoes():
    inp = FakeInput()
    s = DictationSession(inp)
    assert s.apply("Hello there.")
    assert s.apply("How are you?")
    assert inp.log == [("type", "Hello there."), ("type", " How are you?")]
    s.apply("scratch that")
    assert inp.log[-1] == ("key", "BackSpace")
    assert sum(1 for e in inp.log if e == ("key", "BackSpace")) == len(" How are you?")
    s.apply("new paragraph")
    assert inp.log[-2:] == [("key", "Return"), ("key", "Return")]
    assert s.apply("stop dictation") is False


def test_start_phrase():
    assert START_RE.match("Start dictation.")
    assert START_RE.match("hey incanta, start dictation")
    assert not START_RE.match("how do I start dictation on windows")
