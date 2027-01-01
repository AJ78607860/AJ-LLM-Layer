"""Two accounts at one company: the second takes a call that the first turned down. All data is made up."""
import json

import httpx
import pytest

from aj_llm_layer.gateway import Gateway
from aj_llm_layer.gateway.config import load_config
from aj_llm_layer.gateway.errors import ErrorKind, ProviderError
from aj_llm_layer.gateway.providers import CompatibleProvider

from .test_supermarket import SPECS, answer, req, sse

LOW = (402, {"error": {"code": 402, "message": "requires more credits, or fewer max_tokens",
                       "metadata": {"limit_source": "openrouter_credits"}}})
EMPTY = (402, {"error": {"code": 402, "message": "x", "metadata": {"limit_source": "openrouter_key_limit"}}})
BUSY = (429, {"error": {"code": 429, "message": "slow down"}})
BAD_KEY = (401, {"error": {"code": 401, "message": "x"}})


class Company:
    def __init__(self, second_first=False, **says):
        self.says, self.used, self.now = says, [], 0.0
        self.provider = CompatibleProvider("openrouter", SPECS["openrouter"], "one", base_url="https://host.test/v1",
                                           client=httpx.Client(transport=httpx.MockTransport(self)), spare_key="two",
                                           spare_first=second_first,
                                           clock=lambda: self.now)

    def __call__(self, request):
        key = request.headers["authorization"].removeprefix("Bearer ")
        self.used.append(key)
        if key in self.says:
            status, body = self.says[key]
            return httpx.Response(status, json=body)
        if json.loads(request.content).get("stream"):
            return sse({"choices": [{"delta": {"content": "Hi"}, "finish_reason": "stop"}]})(request)
        return answer({"content": "Hi"})

    def ask(self, stream=False):
        if stream:
            return list(self.provider.stream(req(), "m"))[-1].text
        return self.provider.complete(req(), "m").text


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("why,rest", [(LOW, 600), (EMPTY, 600), (BAD_KEY, 600), (BUSY, 20)])
def test_the_second_account_takes_over_and_the_first_is_tried_again_later(why, rest, stream):
    c = Company(one=why)
    assert c.ask(stream) == "Hi" and c.used == ["one", "two"]
    c.now = rest - 1
    assert c.ask(stream) == "Hi" and c.used == ["one", "two", "two"]        # no time lost on the first
    c.now, c.says = rest + 1, {}
    assert c.ask(stream) == "Hi" and c.used[-1] == "one"


def test_the_second_account_is_left_alone_while_the_first_works():
    c = Company(two=EMPTY)
    c.ask(), c.ask(True)
    assert c.used == ["one", "one"]


@pytest.mark.parametrize("one,two,kind", [(LOW, EMPTY, ErrorKind.TOO_COSTLY), (EMPTY, BUSY, ErrorKind.RATE_LIMIT),
                                          (BAD_KEY, EMPTY, ErrorKind.QUOTA), (EMPTY, EMPTY, ErrorKind.QUOTA)])
def test_when_both_refuse_the_mildest_reason_counts(one, two, kind):
    c = Company(one=one, two=two)
    for stream in (False, True):
        with pytest.raises(ProviderError) as exc:
            c.ask(stream)
        assert exc.value.kind is kind
    assert sorted(c.used) == ["one", "one", "two", "two"]


@pytest.mark.parametrize("why", [(400, {"error": {"message": "bad"}}), (404, {}), (503, {})])
def test_failures_that_are_not_about_the_account_do_not_use_the_second(why):
    c = Company(one=why)
    with pytest.raises(ProviderError):
        c.ask()
    assert c.used == ["one"]


def test_an_answer_that_has_started_is_never_sent_twice():
    c = Company()
    broken = sse({"choices": [{"delta": {"content": "Hi"}}]}, {"error": {"code": 429, "message": "x"}}, done=False)
    c.provider._client = httpx.Client(transport=httpx.MockTransport(lambda r: c.used.append("sent") or broken(r)))
    with pytest.raises(ProviderError):
        list(c.provider.stream(req(), "m"))
    assert c.used == ["sent"]


def test_an_answer_says_which_account_gave_it():
    c = Company(one=LOW)
    assert c.provider.complete(req(), "m").account == 2
    c.now, c.says = 601, {}
    assert c.provider.complete(req(), "m").account == 1


@pytest.mark.parametrize("stream", [False, True])
def test_the_second_account_can_go_first_with_the_first_as_its_backup(stream):
    c = Company(second_first=True)
    assert c.ask(stream) == "Hi" and c.used == ["two"]
    c.says = {"two": EMPTY}
    assert c.ask(stream) == "Hi" and c.used == ["two", "two", "one"]
    assert c.ask(stream) == "Hi" and c.used[-1] == "one"
    c.now, c.says = 601, {}
    assert c.ask(stream) == "Hi" and c.used[-1] == "two"


@pytest.mark.parametrize("setting,first", [(None, "b"), ("none", "a"), ("openrouter", "b")])
def test_openrouters_second_key_goes_first_unless_switched_back(setting, first):
    env = {"OPENROUTER_API_KEY": "a", "OPENROUTER_API_KEY_2": "b", **({"AJ_LLM_SECOND_KEY_FIRST": setting} if setting else {})}
    provider = Gateway(load_config(env))._providers["openrouter"]
    assert provider._keys[provider._accounts()[0]] == first
    alone = Gateway(load_config({"OPENROUTER_API_KEY": "a"}))._providers["openrouter"]
    assert alone._accounts() == [0]


def test_no_key_reaches_the_log(caplog):
    Company(one=LOW).ask()
    assert "account_resting provider=openrouter account=1 reason=too_costly seconds=600" in caplog.text
    assert "Bearer" not in caplog.text


@pytest.mark.parametrize("env,keys", [
    ({"OPENROUTER_API_KEY": "a", "OPENROUTER_API_KEY_2": " b "}, ("a", "b")), ({"OPENROUTER_API_KEY": "a"}, ("a", "")),
    ({"OPENROUTER_API_KEY_2": "b"}, ("b", "")), ({"OPENROUTER_API_KEY": "a", "OPENROUTER_API_KEY_2": "a"}, ("a", ""))])
def test_the_second_key_is_read_from_its_own_setting(env, keys):
    config = load_config(env)
    found = next(p for p in config.providers if p.name == "openrouter")
    assert (found.api_key, found.spare_key) == keys and "spare_key" not in repr(found)
    assert [k for k in Gateway(config)._providers["openrouter"]._keys] == [k for k in keys if k]
