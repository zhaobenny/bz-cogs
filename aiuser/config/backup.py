def remove_codex_oauth(value):
    if isinstance(value, dict):
        value.pop("codex_oauth", None)
        for item in value.values():
            remove_codex_oauth(item)
    elif isinstance(value, list):
        for item in value:
            remove_codex_oauth(item)
