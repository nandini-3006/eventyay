"""Drag-and-drop reordering of formset rows on control pages (issue #8551).

Variations, add-ons, answer options and tax rules are part of a larger form, so their order is
saved together with that form: the drag handle only rewrites the Django formset ORDER inputs.
"""

import json

import pytest
from bs4 import BeautifulSoup
from django_scopes import scopes_disabled

from eventyay.base.models import Product, ProductCategory, ProductVariation, Question, QuestionOption, TaxRule
from eventyay.base.models.product import ProductAddOn
from tests.tickets.base import extract_form_fields


pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures('allow_all_entitlements')]


@pytest.fixture(autouse=True)
def site_url(settings):
    settings.SITE_URL = 'https://testserver'


def base(event):
    return f'/control/event/{event.organizer.slug}/{event.slug}'


def get_soup(client, url):
    response = client.get(url)
    assert response.status_code == 200, response.status_code
    return BeautifulSoup(response.content.decode(), 'lxml')


def assert_formset_is_draggable(soup, prefix):
    formset = soup.select_one(f'[data-formset-prefix="{prefix}"]')
    assert formset is not None, prefix
    body = formset.select_one('[data-formset-body]')
    assert body.has_attr('data-dnd-formset')
    forms = body.find_all(attrs={'data-formset-form': True}, recursive=False)
    assert forms
    for form in forms:
        handle = form.select_one('button.dragsort-handle')
        assert handle is not None
        assert handle['type'] == 'button', 'the handle must not submit the form'
        assert form.select_one('input[name$="-ORDER"]') is not None
    # Rows added at runtime come from the empty-form template: they get a handle as well.
    template = formset.select_one('script[data-formset-empty-form]').string
    assert 'dragsort-handle' in template
    assert 'data-formset-move' not in template
    assert not formset.select('[data-formset-move-up-button], [data-formset-move-down-button]')


def swap_order(data, prefix, first, second):
    a, b = f'{prefix}-{first}-ORDER', f'{prefix}-{second}-ORDER'
    data[a], data[b] = data[b], data[a]


@pytest.fixture
def choice_question(event):
    with scopes_disabled():
        product = Product.objects.create(event=event, name='Ticket', default_price=10, admission=True)
        question = Question.objects.create(event=event, question='Size', type=Question.TYPE_CHOICE, position=0)
        question.products.add(product)
        options = [QuestionOption.objects.create(question=question, answer=a, position=i) for i, a in enumerate('SML')]
    return question, options


def test_answer_options_are_dragged_and_saved_in_order(organizer_client, event, choice_question):
    question, options = choice_question
    url = f'{base(event)}/questions/{question.pk}/change'
    soup = get_soup(organizer_client, url)
    assert_formset_is_draggable(soup, 'form')

    form = soup.find(attrs={'name': 'question_0'}).find_parent('form')
    data = extract_form_fields(form)
    assert [data[f'form-{i}-ORDER'] for i in range(3)] == ['1', '2', '3']
    swap_order(data, 'form', 0, 2)  # "L" dragged to the top, "S" to the bottom

    response = organizer_client.post(url, data)

    assert response.status_code == 302
    with scopes_disabled():
        assert [o.answer.localize('en') for o in question.options.order_by('position')] == ['L', 'M', 'S']


@pytest.fixture
def tax_rule(event):
    with scopes_disabled():
        return TaxRule.objects.create(
            event=event,
            name='VAT',
            rate=19,
            custom_rules=json.dumps(
                [
                    {'country': 'DE', 'address_type': '', 'action': 'vat', 'rate': '', 'invoice_text': {}},
                    {'country': 'AT', 'address_type': '', 'action': 'no', 'rate': '', 'invoice_text': {}},
                ]
            ),
        )


def test_tax_rules_are_dragged_and_saved_in_order(organizer_client, event, tax_rule):
    url = f'{base(event)}/settings/tax/{tax_rule.pk}/'
    soup = get_soup(organizer_client, url)
    assert_formset_is_draggable(soup, 'form')

    form = soup.select_one('[data-formset-prefix="form"]').find_parent('form')
    data = extract_form_fields(form)
    swap_order(data, 'form', 0, 1)

    response = organizer_client.post(url, data)

    assert response.status_code == 302
    tax_rule.refresh_from_db()
    assert [rule['country'] for rule in json.loads(tax_rule.custom_rules)] == ['AT', 'DE']


@pytest.fixture
def product_with_variations_and_addons(event):
    with scopes_disabled():
        product = Product.objects.create(event=event, name='Shirt', default_price=10)
        variations = [
            ProductVariation.objects.create(product=product, value=value, position=i)
            for i, value in enumerate(('Red', 'Green', 'Blue'))
        ]
        addon_categories = [
            ProductCategory.objects.create(event=event, name=name, is_addon=True) for name in ('Workshops', 'Food')
        ]
        for i, category in enumerate(addon_categories):
            ProductAddOn.objects.create(base_product=product, addon_category=category, position=i)
    return product, variations, addon_categories


def test_product_variations_and_addons_are_dragged_and_saved_in_order(
    organizer_client, event, product_with_variations_and_addons
):
    product, variations, addon_categories = product_with_variations_and_addons
    url = f'{base(event)}/products/{product.pk}/'
    soup = get_soup(organizer_client, url)
    assert_formset_is_draggable(soup, 'variations')
    assert_formset_is_draggable(soup, 'addons')

    form = soup.select_one('[data-formset-prefix="variations"]').find_parent('form')
    data = extract_form_fields(form)
    swap_order(data, 'variations', 0, 2)
    swap_order(data, 'addons', 0, 1)

    response = organizer_client.post(url, data)

    assert response.status_code == 302, BeautifulSoup(response.content, 'lxml').select('.alert-danger, .has-error')
    with scopes_disabled():
        assert [str(v.value) for v in product.variations.order_by('position', 'id')] == ['Blue', 'Green', 'Red']
        assert [a.addon_category_id for a in product.addons.order_by('position', 'pk')] == [
            addon_categories[1].pk,
            addon_categories[0].pk,
        ]
        # Reordering does not change any other property of the rows.
        assert {v.pk for v in product.variations.all()} == {v.pk for v in variations}
