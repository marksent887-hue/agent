    test_gehirn: str = "openai/gpt-oss-120b"  # nur für kostenlose Testgespräche
    if os.getenv("AI_GATEWAY_API_KEY") and e.stimme.startswith("voice_"):
        fehlt.append("Deine eigene Stimme gibt es nur mit OpenAI-Guthaben. Im kostenlosen Test spricht „juni“.")
