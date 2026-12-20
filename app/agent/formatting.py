"""Turn the agent's reply into the final email text."""

import re

from app.agent.schemas import EmailReply

# "[2]", several ids in one bracket "[7, 8]", or a run of brackets "[7][8]".
CITATION = re.compile(r"\s?((?:\[\d+(?:\s*,\s*\d+)*\])+)")


def add_sources(body: str, sources: list[dict]) -> str:
    """Turn the model's [n] markers into a Sources list built from real search results.

    The model only writes numbers; every URL comes from what the search tool returned,
    so a link can't be invented. Markers that match no result are removed, and the
    cited sources are renumbered 1, 2, 3 in the order they appear.
    """
    by_id = {source["id"]: source for source in sources}
    cited: list[dict] = []

    def renumber(match: re.Match) -> str:
        numbers = []
        for source_id in re.findall(r"\d+", match.group(1)):
            source = by_id.get(int(source_id))
            if source is None:
                continue
            if source not in cited:
                cited.append(source)
            numbers.append(cited.index(source) + 1)
        return " " + "".join(f"[{n}]" for n in numbers) if numbers else ""

    body = CITATION.sub(renumber, body)
    if not cited:
        return body
    lines = [f"[{n}] {source['title']}\n    {source['url']}" for n, source in enumerate(cited, 1)]
    return body + "\n\nSources:\n" + "\n".join(lines)


def compose_email(reply: EmailReply, signature: str, sources: list[dict] | None = None) -> str:
    """The model writes the greeting and body; sources and the signature come from us."""
    body = add_sources(reply.reply_body.strip(), sources or [])
    return f"{body}\n\n{signature}"
