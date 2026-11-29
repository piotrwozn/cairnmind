"""A search that does not fit the context is left out; the ask answers or refuses from what it holds (#604).

The measured shape: a first prompt of about 21,000 characters, a first search of about 7,500 and a second search
of about 7,000 against a guard of 32,768 characters. Before the change the third call was refused and the ask
ended `partial` with `context_budget`, with no answer and no refusal.
"""
from __future__ import annotations

import json

from test_knowledge import FakeOllama, calls, document, final, workspace  # noqa: F401  (workspace is a fixture)

from cairnmind.agents.agent import INITIAL_HITS, LEFT_OUT_BY_BUDGET, KnowledgeAgent

QUESTION = "What is the retry budget?"
RETRY_QUOTE = 'settings["retry_budget_0_0"] = "five attempts"'
ZEBRA_QUOTE = 'quota["zebra_0_0"] = "forty stripes"'


def size(messages):
    return sum(len(json.dumps(message, ensure_ascii=False)) for message in messages)


def shape(store, project):
    """Twelve documents on retries (ten of them are the first prompt) and six on zebras, found only by a search."""
    retry = [document(store, project, "\n".join(
        f'    settings["retry_budget_{index}_{line}"] = "five attempts"  # retry budget, "quoted" {line}'
        for line in range(40)), uri=f"notes://retry-{index}")[0] for index in range(INITIAL_HITS + 2)]
    zebra = [document(store, project, "\n".join(
        f'    quota["zebra_{index}_{line}"] = "forty stripes"  # zebra stripes, "quoted" {line}'
        for line in range(40)), uri=f"notes://zebra-{index}")[0] for index in range(6)]
    return retry, zebra


SEARCHES = [calls(("search", {"query": "retry budget settings"})), calls(("search", {"query": "zebra stripes quota"}))]


async def test_a_second_search_that_does_not_fit_is_left_out_and_the_ask_answers(workspace):  # noqa: F811
    store, project, settings = workspace
    retry, _ = shape(store, project)
    model = FakeOllama([*SEARCHES, final(retry[0]["id"], RETRY_QUOTE, "Five attempts.")])
    result = await KnowledgeAgent(store, settings, model).ask(project["id"], QUESTION)
    limit = result["diagnostics"]["budget"]["context_limit_chars"]
    # the measured shape: the first call and the first search fit, the second search alone would not
    first, second = (size(model.calls[1]["messages"]), size(model.calls[2]["messages"]))
    assert 17000 < size(model.calls[0]["messages"]) < 24000 and first < limit
    assert result["diagnostics"]["code"] != "context_budget", json.dumps(result["diagnostics"])
    assert len(model.calls) == 3 and model.calls[2]["tools"] is None and second <= limit
    assert model.calls[2]["messages"][-1] == {"role": "tool", "tool_name": "search", "content": LEFT_OUT_BY_BUDGET}
    assert "zebra_" not in json.dumps(model.calls[2]["messages"])
    assert result["status"] == "complete" and result["sources"][0]["quote"] == RETRY_QUOTE
    shed = result["diagnostics"]["excerpts_shed"]
    assert shed["results"] == 1 and shed["hits"] == 6 and shed["chars"] > limit - first


async def test_a_source_left_out_for_lack_of_room_cannot_be_cited(workspace):  # noqa: F811
    store, project, settings = workspace
    _, zebra = shape(store, project)
    model = FakeOllama([*SEARCHES, final(zebra[0]["id"], ZEBRA_QUOTE, "Forty stripes."),
                        final(zebra[0]["id"], ZEBRA_QUOTE, "Forty stripes.")])  # the repair repeats it
    result = await KnowledgeAgent(store, settings, model).ask(project["id"], QUESTION)
    assert result["status"] != "complete"
    assert all(source["id"] != zebra[0]["id"] for source in result["sources"])
    assert "The model cited a source it did not read." in json.dumps(result)
    assert result["diagnostics"]["excerpts_shed"]["results"] == 1


async def test_a_model_that_asks_for_a_tool_after_a_result_was_left_out_ends_without_an_answer(workspace):  # noqa: F811
    store, project, settings = workspace
    shape(store, project)
    model = FakeOllama([*SEARCHES, SEARCHES[1]])
    result = await KnowledgeAgent(store, settings, model).ask(project["id"], QUESTION)
    assert result["status"] == "partial" and result["diagnostics"]["code"] == "insufficient_evidence"
    assert len(model.calls) == 4 and model.calls[3]["tools"] is None  # the fourth is the second look, without tools


async def test_the_call_after_a_left_out_result_stays_under_the_guard(workspace):  # noqa: F811
    store, project, settings = workspace
    retry, _ = shape(store, project)
    # room for the note on every system (the paths in the prompt differ in length), none for the text or a search
    settings.num_ctx = 17500
    # three searches in one turn, with model text of 6,000 characters beside them: one note, and the text goes
    turn ={**calls(*[("search", {"query": "zebra stripes quota"})] * 3), "content": "x" * 6000}
    model = FakeOllama([SEARCHES[0], turn, final(retry[0]["id"], RETRY_QUOTE, "Five attempts.")])
    result = await KnowledgeAgent(store, settings, model).ask(project["id"], QUESTION)
    limit = result["diagnostics"]["budget"]["context_limit_chars"]
    assert len(model.calls) == 3, json.dumps(result["diagnostics"])
    assert size(model.calls[2]["messages"]) <= limit and result["status"] == "complete"
    assert sum(m["role"] == "tool" for m in model.calls[2]["messages"]) == 2  # the first search and one note
    assert result["diagnostics"]["excerpts_shed"]["results"] == 1


async def test_a_first_prompt_that_does_not_fit_is_still_a_failed_ask(workspace):  # noqa: F811
    store, project, settings = workspace
    retry, _ = shape(store, project)
    settings.num_ctx = 1  # the guard has a floor of 12,000 characters; the first prompt is about 21,000
    model = FakeOllama([final(retry[0]["id"], RETRY_QUOTE)])
    result = await KnowledgeAgent(store, settings, model).ask(project["id"], QUESTION)
    assert result["status"] == "partial" and result["diagnostics"]["code"] == "context_budget"
    assert model.calls == [] and "excerpts_shed" not in result["diagnostics"]
