"""Skills (Markdown playbooks), macros (teach mode) and routines (schedules).

Runtime hooks:
    from incanta.skills import prompt_snippet, get_library, start_routines
    system_prompt += prompt_snippet()
    hit = get_library().match(user_text)      # optional deterministic trigger match
    start_routines(run_prompt)                # run_prompt: async (text) -> None
"""

from incanta.skills.loader import Skill, SkillLibrary, get_library, parse_skill, prompt_snippet
from incanta.skills.routines import start_routines

__all__ = ["Skill", "SkillLibrary", "get_library", "parse_skill", "prompt_snippet", "start_routines"]
