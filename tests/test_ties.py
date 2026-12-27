from playlist.graph.ties import assemble_tie_facts, classify_role


def test_role_classification():
    assert classify_role("Producer") == "production"
    assert classify_role("Executive Producer") == "production"
    assert classify_role("Arranger") == "production"
    assert classify_role("Composer") == "writing"
    assert classify_role("Mixing Engineer") == "technical"
    assert classify_role("Bass Guitar") == "performance"
    assert classify_role("Remix") == "remix"


def test_same_person_multiple_roles_collapse_to_one_tie():
    facts = assemble_tie_facts([
        {"person_name": "Pat", "role": "Producer", "via": "on 'X'"},
        {"person_name": "Pat", "role": "Composer", "via": "on 'X'"},
        {"person_name": "Pat", "role": "Bass", "via": "on 'X'"},
    ])
    assert len(facts) == 1
    assert set(facts[0].link_types) == {"production", "writing", "performance"}


def test_distinct_people_are_independent_ties():
    facts = assemble_tie_facts([
        {"person_name": "Pat", "role": "Producer"},
        {"person_name": "Jo", "role": "Composer"},
    ])
    assert len(facts) == 2
