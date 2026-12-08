import joblib
import numpy as np
import pytest

from src.models.train import build_pipeline
from src.nlp.preprocessing import SpanishTokenizer, normalize


def test_normalization_urls_emoji_and_accents():
    assert normalize('¡No pagué 20! Visita https://ejemplo.com 😊') == 'no pagué 20 visita'
    assert normalize('') == ''
    assert normalize('😀!!!') == ''
    with pytest.raises(TypeError):
        normalize(None)


def test_stopwords_and_negations_are_explained():
    tokenizer = SpanishTokenizer()
    trace = tokenizer.trace('No puedo usar el cupón y nunca recibí descuento')
    assert {'no', 'nunca'} <= set(trace['tokens_kept'])
    assert {'el', 'y'} <= set(trace['stopwords_removed'])
    assert tokenizer('') == []
    assert SpanishTokenizer(remove_stopwords=False).trace('el cupón')['tokens_kept'] == ['el', 'cupón']
    assert SpanishTokenizer()('comprando productos')[0] == 'compr'


def test_lemmatization_uses_spanish_model():
    tokenizer = SpanishTokenizer('lemmatization', remove_stopwords=False)
    trace = tokenizer.trace('Las ofertas llegaron')
    assert trace['tokens_transformed'] == ['el', 'oferta', 'llegar']
    assert tokenizer('') == []


def test_pipeline_fits_only_training_and_roundtrips(tmp_path):
    model = build_pipeline(ngrams=2)
    model.fit(['factura cobrada', 'cupón descuento'], ['Finanzas', 'Marketing'])
    tfidf = model.named_steps['tfidf']
    before = dict(tfidf.vocabulary_)
    examples = ['palabrainventada cupón', 'factura cobrada']
    predictions = model.predict(examples)
    probabilities = model.predict_proba(examples)
    assert tfidf.vocabulary_ == before
    assert 'palabrainvent' not in before
    assert any(' ' in term for term in before)
    path = tmp_path / 'pipeline.joblib'
    joblib.dump(model, path)
    restored = joblib.load(path)
    assert restored.predict(examples).tolist() == predictions.tolist()
    np.testing.assert_allclose(restored.predict_proba(examples), probabilities)


def test_fold_accents_merges_accented_and_plain_tokens():
    for method in ('stemming', 'lemmatization'):
        tok = SpanishTokenizer(method, fold_accents=True)
        t1 = tok.trace('No puedo iniciar sesión en la aplicación con cupón')
        t2 = tok.trace('No puedo iniciar sesion en la aplicacion con cupon')
        assert t1['tokens_folded'] == t1['tokens_transformed']
        assert t1['tokens_transformed'] == t2['tokens_transformed']
        assert 'no' in t1['tokens_transformed']
    stem_tok = SpanishTokenizer('stemming', fold_accents=True)
    assert stem_tok('contraseña página') == stem_tok('contrasena pagina')


def test_v3_artifact_compatibility_preserves_exact_predictions():
    """Caso 20: cargar pipeline.joblib de v3 con el tokenizador nuevo produce predicciones idénticas."""
    import json
    from sklearn.metrics import accuracy_score, f1_score
    from src.models.train import LABELS, ROOT, load_data

    v3_dir = ROOT / 'artifacts/comparison_customers_v3'
    val_real = ROOT / 'data/processed/model_customers/validation_real.csv'
    if not (v3_dir / 'pipeline.joblib').is_file() or not val_real.is_file():
        pytest.skip('Artefacto v3 o validation_real no disponibles localmente.')

    model = joblib.load(v3_dir / 'pipeline.joblib')
    tok = model.named_steps['tfidf'].tokenizer
    assert tok.fold_accents is False

    report = json.loads((v3_dir / 'report.json').read_text(encoding='utf-8'))
    expected_metrics = report['finalists'][report['selected']['model']]['validation_real']
    texts, labels = load_data(val_real)
    preds = model.predict(texts)
    assert abs(float(accuracy_score(labels, preds)) - expected_metrics['accuracy']) < 1e-12
    assert abs(float(f1_score(labels, preds, labels=LABELS, average='macro', zero_division=0)) - expected_metrics['f1_macro']) < 1e-12
