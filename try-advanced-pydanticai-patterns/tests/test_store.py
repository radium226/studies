from pydantic_ai.messages import CompactionPart, ModelRequest, ModelResponse, TextPart, UserPromptPart

from radium226.chat.store import ConversationStore


async def test_create_list_resolve(conversations: ConversationStore) -> None:
    first = await conversations.create("work")
    second = await conversations.create()

    assert [c.id for c in await conversations.list_all()] == [second.id, first.id]
    assert (await conversations.resolve("work")) == first
    assert (await conversations.resolve(f"#{second.id}")) == second
    assert (await conversations.resolve("nope")) is None
    assert (await conversations.latest()) == second


async def test_save_turn_keeps_raw_log_and_context(conversations: ConversationStore) -> None:
    conversation = await conversations.create()
    request = ModelRequest(parts=[UserPromptPart(content="hello")])
    response = ModelResponse(parts=[TextPart(content="hi!")])
    await conversations.save_turn(conversation.id, [request, response], [request, response])

    context = await conversations.load_context(conversation.id)
    assert [type(m) for m in context] == [ModelRequest, ModelResponse]
    assert await conversations.pending_turns(conversation.id) == 1

    messages, upto = await conversations.pending_messages(conversation.id)
    assert len(messages) == 2
    await conversations.mark_extracted(conversation.id, upto)
    assert await conversations.pending_turns(conversation.id) == 0


async def test_compaction_summary_goes_to_context_only(conversations: ConversationStore) -> None:
    conversation = await conversations.create()
    summary = ModelResponse(parts=[CompactionPart(content="summary of earlier turns")])
    request = ModelRequest(parts=[UserPromptPart(content="and now?")])
    answer = ModelResponse(parts=[TextPart(content="now this")])
    await conversations.save_turn(conversation.id, [summary, request, answer], [summary, request, answer])

    assert len(await conversations.load_context(conversation.id)) == 3
    raw, _ = await conversations.pending_messages(conversation.id)
    assert len(raw) == 2
