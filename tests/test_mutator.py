from rolloutrisk.engine import analyze
from rolloutrisk.mutate import RECIPES, apply_recipe, covered_rules, generate
from rolloutrisk.rules import CATALOGUE

SEED = 14


def observed(analysis):
    return sorted((f.rule, f.effect, f.key, tuple(f.path)) for f in analysis.findings)


def expected(mutation):
    return sorted(e.as_tuple() for e in mutation.expected)


def test_the_unmutated_release_has_no_findings(release41):
    assert analyze(release41, release41).findings == ()


def test_every_catalogue_rule_has_a_mutation_recipe():
    assert {rule.id for rule in CATALOGUE} == covered_rules()


def test_300_seeded_mutations_are_classified_as_the_catalogue_expects(release41):
    mutations = generate(release41, SEED, 300)
    assert len(mutations) == 300
    failures = [
        (m.recipe, m.key.label)
        for m in mutations
        if observed(analyze(release41, m.release)) != expected(m)
    ]
    assert failures == []


def test_seeded_mutations_exercise_every_recipe(release41):
    used = {m.recipe for m in generate(release41, SEED, 300)}
    assert used == {recipe.name for recipe in RECIPES}


def test_mutation_generation_is_deterministic(release41):
    first = [(m.recipe, m.key, m.expected) for m in generate(release41, SEED, 50)]
    second = [(m.recipe, m.key, m.expected) for m in generate(release41, SEED, 50)]
    assert first == second
    other = [(m.recipe, m.key, m.expected) for m in generate(release41, SEED + 1, 50)]
    assert first != other


def test_every_recipe_on_every_fitting_object_matches_the_catalogue(release41):
    checked = 0
    for recipe in RECIPES:
        for key in sorted(release41.objects, key=lambda k: k.sort_key):
            if recipe.kinds and key.kind not in recipe.kinds:
                continue
            for seed in (1, 2):
                mutation = apply_recipe(recipe, key, release41, seed)
                if mutation is None:
                    continue
                checked += 1
                got = observed(analyze(release41, mutation.release))
                assert got == expected(mutation), (recipe.name, key.label, seed)
    assert checked > 300


def test_mutations_do_not_modify_the_source_release(release41):
    before = {k: repr(v) for k, v in release41.objects.items()}
    generate(release41, SEED, 100)
    assert before == {k: repr(v) for k, v in release41.objects.items()}
