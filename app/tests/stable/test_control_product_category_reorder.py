"""Drag-and-drop reordering of products and product categories (issue #8551)."""

import json
from decimal import Decimal

import pytest
from bs4 import BeautifulSoup
from django.test import Client
from django.urls import NoReverseMatch, reverse
from django_scopes import scopes_disabled

from eventyay.base.models import Event, LogEntry, Product, ProductCategory, Quota


@pytest.fixture(autouse=True)
def site_url(settings):
    settings.SITE_URL = 'https://testserver'


@pytest.fixture
def real_cache(settings):
    """The test settings use a dummy cache; cache invalidation needs a real one."""
    from django.core.cache import cache

    settings.CACHES = {
        'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache', 'LOCATION': 'reorder-tests'}
    }
    cache.clear()
    yield
    cache.clear()


def control_url(event, name, **kwargs):
    return reverse(name, kwargs={'organizer': event.organizer.slug, 'event': event.slug, **kwargs})


def post_order(client, url, ids, **extra):
    return client.post(url, json.dumps({'ids': ids}), content_type='application/json', **extra)


def positions(objects):
    for obj in objects:
        obj.refresh_from_db()
    return [obj.position for obj in objects]


def ordered_pks(queryset):
    return list(queryset.order_by('position', 'id').values_list('pk', flat=True))


@pytest.fixture
def categories(event):
    with scopes_disabled():
        return [ProductCategory.objects.create(event=event, name=f'Category {i}', position=i) for i in range(4)]


@pytest.fixture
def products(event, categories):
    """Four products in category 0, two in category 1 and two without a category."""
    with scopes_disabled():
        quota = Quota.objects.create(event=event, name='Quota', size=None)
        result = {}
        for key, category, count in (('a', categories[0], 4), ('b', categories[1], 2), ('none', None, 2)):
            result[key] = []
            for i in range(count):
                product = Product.objects.create(
                    event=event,
                    name=f'Product {key}{i}',
                    category=category,
                    default_price=Decimal('10.00'),
                    position=i,
                    active=True,
                )
                quota.products.add(product)
                result[key].append(product)
        return result


@pytest.fixture
def reorder_products_url(event):
    return control_url(event, 'control:event.products.reorder')


@pytest.fixture
def reorder_categories_url(event):
    return control_url(event, 'control:event.products.categories.reorder')


# --- Products: organizer interface -------------------------------------------------------------


@pytest.mark.django_db
def test_product_list_renders_one_sortable_list_per_category(organizer_client, event, products, reorder_products_url):
    response = organizer_client.get(control_url(event, 'control:event.products'))
    assert response.status_code == 200
    soup = BeautifulSoup(response.content.decode(), 'lxml')
    table = soup.select_one('table.tickets-table')
    bodies = table.select('tbody[data-dnd-url]')

    assert [body['data-dnd-url'] for body in bodies] == [reorder_products_url] * 3
    with scopes_disabled():
        category_ids = [str(p.category_id) for p in (products['a'][0], products['b'][0])]
    # Uncategorized products come first, like on the public ticket shop.
    assert [body['data-dnd-group'] for body in bodies] == ['none', *category_ids]
    assert [row['data-dnd-id'] for row in bodies[1].select('tr[data-dnd-id]')] == [str(p.pk) for p in products['a']]
    for row in table.select('tr[data-dnd-id]'):
        first_cell = row.find('td')
        handle = first_cell.select_one('button.dragsort-handle')
        assert handle is not None, 'the drag handle must be in the first (left) cell'
        assert handle['type'] == 'button'
        assert handle['aria-label'].startswith('Move product')
    assert not table.select('.fa-arrow-up, .fa-arrow-down, .list-reorder')
    # dragndroplist.js falls back to this token if the CSRF cookie cannot be read.
    assert soup.select_one('input[name="csrfmiddlewaretoken"]') is not None


def test_up_and_down_routes_are_gone():
    for name in (
        'control:event.products.up',
        'control:event.products.down',
        'control:event.products.categories.up',
        'control:event.products.categories.down',
    ):
        with pytest.raises(NoReverseMatch):
            reverse(name, kwargs={'organizer': 'o', 'event': 'e', 'product': 1, 'category': 1})


@pytest.mark.django_db
@pytest.mark.parametrize(
    'new_order',
    [
        [3, 0, 1, 2],  # last to first
        [1, 2, 3, 0],  # first to last
        [0, 2, 1, 3],  # middle
    ],
    ids=['to-first', 'to-last', 'middle'],
)
def test_product_moves_within_category(organizer_client, event, products, reorder_products_url, new_order):
    category_products = products['a']
    ids = [category_products[i].pk for i in new_order]

    response = post_order(organizer_client, reorder_products_url, ids)

    assert response.status_code == 200
    assert response.json() == {'ok': True}
    with scopes_disabled():
        assert ordered_pks(Product.objects.filter(category=category_products[0].category)) == ids
        assert positions([Product.objects.get(pk=pk) for pk in ids]) == [0, 1, 2, 3]


@pytest.mark.django_db
def test_product_order_persists_after_reload(organizer_client, event, products, reorder_products_url):
    ids = [p.pk for p in reversed(products['a'])]
    post_order(organizer_client, reorder_products_url, ids)

    soup = BeautifulSoup(organizer_client.get(control_url(event, 'control:event.products')).content, 'lxml')
    body = soup.select('tbody[data-dnd-url]')[1]
    assert [int(row['data-dnd-id']) for row in body.select('tr[data-dnd-id]')] == ids


@pytest.mark.django_db
def test_product_reorder_keeps_categories_and_other_lists(organizer_client, event, products, reorder_products_url):
    with scopes_disabled():
        before_b = positions(products['b'])
        before_none = positions(products['none'])
        before_categories = {p.pk: p.category_id for group in products.values() for p in group}

    response = post_order(organizer_client, reorder_products_url, [p.pk for p in reversed(products['a'])])

    assert response.status_code == 200
    with scopes_disabled():
        assert positions(products['b']) == before_b
        assert positions(products['none']) == before_none
        after = {p.pk: p.category_id for p in Product.objects.filter(event=event)}
    assert after == before_categories


@pytest.mark.django_db
def test_products_cannot_be_moved_across_categories(organizer_client, event, products, reorder_products_url):
    mixed = [products['b'][0].pk, products['a'][0].pk]
    with scopes_disabled():
        before = positions(products['a'] + products['b'])

    response = post_order(organizer_client, reorder_products_url, mixed)

    assert response.status_code == 400
    assert response.json()['ok'] is False
    with scopes_disabled():
        assert positions(products['a'] + products['b']) == before
        assert products['a'][0].category_id != products['b'][0].category_id


@pytest.mark.django_db
def test_categorized_and_uncategorized_products_cannot_be_mixed(organizer_client, products, reorder_products_url):
    response = post_order(organizer_client, reorder_products_url, [products['none'][0].pk, products['a'][0].pk])
    assert response.status_code == 400


@pytest.mark.django_db
def test_uncategorized_products_can_be_reordered(organizer_client, event, products, reorder_products_url):
    ids = [products['none'][1].pk, products['none'][0].pk]

    response = post_order(organizer_client, reorder_products_url, ids)

    assert response.status_code == 200
    with scopes_disabled():
        assert ordered_pks(Product.objects.filter(event=event, category__isnull=True)) == ids
        assert all(p.category_id is None for p in Product.objects.filter(pk__in=ids))


@pytest.mark.django_db
def test_paginated_product_reorder_only_swaps_visible_rows(organizer_client, event, products, reorder_products_url):
    """With 3 products per page, page 1 shows the two uncategorized products and a0; page 2 a1-a3."""
    list_url = control_url(event, 'control:event.products')
    soup = BeautifulSoup(organizer_client.get(list_url, {'page_size': 3, 'page': 2}).content, 'lxml')
    visible = [int(row['data-dnd-id']) for row in soup.select('tbody[data-dnd-url] tr[data-dnd-id]')]
    a = [p.pk for p in products['a']]
    assert visible == a[1:4]

    response = post_order(organizer_client, reorder_products_url, list(reversed(visible)))

    assert response.status_code == 200
    with scopes_disabled():
        # a0 lives on page 1 and keeps its slot; the visible rows are reversed around it.
        assert ordered_pks(Product.objects.filter(category=products['a'][0].category)) == [a[0], a[3], a[2], a[1]]


@pytest.mark.django_db
def test_products_with_equal_positions_are_ordered_deterministically(
    organizer_client, event, products, reorder_products_url
):
    with scopes_disabled():
        Product.objects.filter(pk__in=[p.pk for p in products['a']]).update(position=0)
    ids = [p.pk for p in products['a']]
    swapped = [ids[1], ids[0]]

    response = post_order(organizer_client, reorder_products_url, swapped)

    assert response.status_code == 200
    with scopes_disabled():
        # Ties are broken by id, so the untouched products keep their relative order.
        assert ordered_pks(Product.objects.filter(pk__in=ids)) == [ids[1], ids[0], ids[2], ids[3]]


@pytest.mark.django_db
@pytest.mark.parametrize(
    'body',
    [
        'not json',
        json.dumps([1, 2]),
        json.dumps({'ids': []}),
        json.dumps({'ids': 'abc'}),
        json.dumps({'ids': ['1a']}),
        json.dumps({'ids': [-1]}),
        json.dumps({'ids': [True]}),
        json.dumps({'ids': [1.5]}),
        json.dumps({'ids': ['²']}),
        json.dumps({'ids': ['1' * 5000]}),
        json.dumps({'ids': [2**63]}),
    ],
    ids=[
        'malformed',
        'not-object',
        'empty',
        'not-list',
        'non-numeric',
        'negative',
        'bool',
        'float',
        'superscript-digit',
        'oversized-string',
        'out-of-range',
    ],
)
def test_invalid_product_order_is_rejected(organizer_client, products, reorder_products_url, body):
    with scopes_disabled():
        before = positions(products['a'])
    response = organizer_client.post(reorder_products_url, body, content_type='application/json')
    assert response.status_code == 400
    assert response.json()['ok'] is False
    with scopes_disabled():
        assert positions(products['a']) == before


@pytest.mark.django_db
def test_duplicate_product_ids_are_rejected(organizer_client, products, reorder_products_url):
    pk = products['a'][0].pk
    response = post_order(organizer_client, reorder_products_url, [pk, str(pk)])
    assert response.status_code == 400
    assert 'duplicate' in response.json()['error'].lower()


@pytest.mark.django_db
def test_unknown_and_foreign_product_ids_are_rejected(
    organizer_client, organizer, event, products, reorder_products_url
):
    with scopes_disabled():
        other_event = Event.objects.create(
            organizer=organizer, name='Other', slug='other', date_from=event.date_from, currency='USD'
        )
        foreign = Product.objects.create(event=other_event, name='Foreign', default_price=1, position=0)
        before = positions(products['a'])

    for ids in ([products['a'][0].pk, foreign.pk], [products['a'][0].pk, 999999]):
        response = post_order(organizer_client, reorder_products_url, ids)
        assert response.status_code == 404
    with scopes_disabled():
        assert positions(products['a']) == before
        foreign.refresh_from_db()
        assert foreign.position == 0


@pytest.mark.django_db
def test_product_reorder_rejects_get(organizer_client, reorder_products_url):
    assert organizer_client.get(reorder_products_url).status_code == 405


@pytest.mark.django_db
def test_product_reorder_requires_csrf_token(user, team, event, products, reorder_products_url):
    client = Client(enforce_csrf_checks=True)
    client.force_login(user)
    ids = [p.pk for p in reversed(products['a'])]

    assert post_order(client, reorder_products_url, ids).status_code == 403
    with scopes_disabled():
        assert positions(products['a']) == [0, 1, 2, 3]

    # The product list renders a token and sets the cookie that dragndroplist.js sends back.
    client.get(control_url(event, 'control:event.products'))
    token = client.cookies['eventyay_csrftoken'].value
    assert post_order(client, reorder_products_url, ids, HTTP_X_CSRFTOKEN=token).status_code == 200


@pytest.mark.django_db
def test_product_reorder_requires_can_change_items(client, user, organizer, team, products, reorder_products_url):
    team.can_change_items = False
    team.save()
    client.force_login(user)
    with scopes_disabled():
        before = positions(products['a'])

    response = post_order(client, reorder_products_url, [p.pk for p in reversed(products['a'])])

    assert response.status_code == 403
    with scopes_disabled():
        assert positions(products['a']) == before


@pytest.mark.django_db
def test_product_reorder_denied_for_team_of_other_event(
    client, user, organizer, event, team, products, reorder_products_url
):
    with scopes_disabled():
        other_event = Event.objects.create(
            organizer=organizer, name='Other', slug='other', date_from=event.date_from, currency='USD'
        )
    team.all_events = False
    team.save()
    team.limit_events.add(other_event)
    client.force_login(user)

    response = post_order(client, reorder_products_url, [p.pk for p in reversed(products['a'])])

    assert response.status_code in (403, 404)


@pytest.mark.django_db
def test_anonymous_product_reorder_is_redirected_to_login(client, products, reorder_products_url):
    response = post_order(client, reorder_products_url, [p.pk for p in products['a']])
    assert response.status_code == 302
    with scopes_disabled():
        assert positions(products['a']) == [0, 1, 2, 3]


@pytest.mark.django_db
def test_failed_product_reorder_leaves_no_partial_update(
    organizer_client, event, products, reorder_products_url, monkeypatch
):
    def fail(*args, **kwargs):
        raise RuntimeError('logging failed')

    monkeypatch.setattr(Event, 'log_action', fail)
    with pytest.raises(RuntimeError):
        post_order(organizer_client, reorder_products_url, [p.pk for p in reversed(products['a'])])
    with scopes_disabled():
        assert positions(products['a']) == [0, 1, 2, 3]


@pytest.mark.django_db
def test_product_reorder_is_logged_and_clears_event_cache(
    real_cache, organizer_client, event, products, reorder_products_url, django_capture_on_commit_callbacks
):
    event.cache.set('marker', 'stale')
    ids = [p.pk for p in reversed(products['a'])]

    with django_capture_on_commit_callbacks(execute=True):
        post_order(organizer_client, reorder_products_url, ids)

    # Every request loads the event afresh; the cache namespace was bumped for all of them.
    assert Event.objects.get(pk=event.pk).cache.get('marker') is None
    with scopes_disabled():
        entry = LogEntry.objects.filter(action_type='eventyay.event.products.reordered').get()
    assert entry.parsed_data['order'] == ids


@pytest.mark.django_db
def test_unchanged_product_order_does_not_log_or_clear_cache(
    real_cache, organizer_client, event, products, reorder_products_url, django_capture_on_commit_callbacks
):
    event.cache.set('marker', 'kept')
    with django_capture_on_commit_callbacks(execute=True):
        response = post_order(organizer_client, reorder_products_url, [p.pk for p in products['a']])
    assert response.status_code == 200
    assert Event.objects.get(pk=event.pk).cache.get('marker') == 'kept'
    with scopes_disabled():
        assert not LogEntry.objects.filter(action_type='eventyay.event.products.reordered').exists()


# --- Categories --------------------------------------------------------------------------------


@pytest.mark.django_db
def test_category_list_renders_sortable_rows(organizer_client, event, categories, reorder_categories_url):
    soup = BeautifulSoup(organizer_client.get(control_url(event, 'control:event.products.categories')).content, 'lxml')
    body = soup.select_one('tbody[data-dnd-url]')
    assert body['data-dnd-url'] == reorder_categories_url
    rows = body.select('tr[data-dnd-id]')
    assert [row['data-dnd-id'] for row in rows] == [str(c.pk) for c in categories]
    for row in rows:
        assert row.find('td').select_one('button.dragsort-handle')['aria-label'].startswith('Move category')
    assert not soup.select('.fa-arrow-up, .fa-arrow-down, .list-reorder')


@pytest.mark.django_db
@pytest.mark.parametrize(
    'new_order',
    [[3, 0, 1, 2], [1, 2, 3, 0], [0, 2, 1, 3]],
    ids=['to-first', 'to-last', 'middle'],
)
def test_category_moves(organizer_client, event, categories, reorder_categories_url, new_order):
    ids = [categories[i].pk for i in new_order]
    response = post_order(organizer_client, reorder_categories_url, ids)
    assert response.status_code == 200
    with scopes_disabled():
        assert ordered_pks(ProductCategory.objects.filter(event=event)) == ids


@pytest.mark.django_db
def test_category_reorder_does_not_touch_products(
    organizer_client, event, categories, products, reorder_categories_url
):
    with scopes_disabled():
        before = {p.pk: (p.category_id, p.position) for p in Product.objects.filter(event=event)}
    post_order(organizer_client, reorder_categories_url, [c.pk for c in reversed(categories)])
    with scopes_disabled():
        assert {p.pk: (p.category_id, p.position) for p in Product.objects.filter(event=event)} == before


@pytest.mark.django_db
def test_paginated_category_reorder_keeps_other_pages(organizer_client, event, categories, reorder_categories_url):
    soup = BeautifulSoup(
        organizer_client.get(
            control_url(event, 'control:event.products.categories'), {'page_size': 2, 'page': 2}
        ).content,
        'lxml',
    )
    visible = [int(row['data-dnd-id']) for row in soup.select('tbody[data-dnd-url] tr[data-dnd-id]')]
    assert visible == [categories[2].pk, categories[3].pk]

    post_order(organizer_client, reorder_categories_url, list(reversed(visible)))

    with scopes_disabled():
        assert ordered_pks(ProductCategory.objects.filter(event=event)) == [
            categories[0].pk,
            categories[1].pk,
            categories[3].pk,
            categories[2].pk,
        ]


@pytest.mark.django_db
def test_invalid_category_orders_are_rejected(organizer_client, organizer, event, categories, reorder_categories_url):
    with scopes_disabled():
        other_event = Event.objects.create(
            organizer=organizer, name='Other', slug='other', date_from=event.date_from, currency='USD'
        )
        foreign = ProductCategory.objects.create(event=other_event, name='Foreign')
    assert post_order(organizer_client, reorder_categories_url, [categories[0].pk] * 2).status_code == 400
    assert post_order(organizer_client, reorder_categories_url, ['x']).status_code == 400
    assert post_order(organizer_client, reorder_categories_url, [categories[0].pk, foreign.pk]).status_code == 404
    with scopes_disabled():
        assert positions(categories) == [0, 1, 2, 3]


@pytest.mark.django_db
def test_category_reorder_permissions_and_method(client, user, team, categories, reorder_categories_url):
    client.force_login(user)
    assert client.get(reorder_categories_url).status_code == 405
    team.can_change_items = False
    team.save()
    assert post_order(client, reorder_categories_url, [c.pk for c in reversed(categories)]).status_code == 403
    with scopes_disabled():
        assert positions(categories) == [0, 1, 2, 3]


@pytest.mark.django_db
def test_new_and_copied_categories_are_appended(organizer_client, event, categories):
    add_url = control_url(event, 'control:event.products.categories.add')
    organizer_client.post(add_url, {'name_0': 'Brand new'})
    organizer_client.post(f'{add_url}?copy_from={categories[0].pk}', {'name_0': 'Copy of first'})
    with scopes_disabled():
        names = [str(c.name) for c in ProductCategory.objects.filter(event=event)]
    assert names[-2:] == ['Brand new', 'Copy of first']


# --- Public ticket shop ------------------------------------------------------------------------


def widget_order(client, event):
    response = client.get(f'/{event.organizer.slug}/{event.slug}/widget/product_list')
    assert response.status_code == 200
    data = response.json()
    assert data['error'] is None, data['error']
    return [(category['id'], [item['id'] for item in category['items']]) for category in data['items_by_category']]


@pytest.mark.django_db
def test_public_shop_follows_organizer_order(
    real_cache,
    organizer_client,
    client,
    event,
    categories,
    products,
    reorder_products_url,
    reorder_categories_url,
    django_capture_on_commit_callbacks,
):
    event.settings.set('timezone', 'UTC')
    event.tickets_published = True
    event.save()
    a, b, uncategorized = ([p.pk for p in products[k]] for k in ('a', 'b', 'none'))
    assert widget_order(client, event) == [
        (None, uncategorized),
        (categories[0].pk, a),
        (categories[1].pk, b),
    ]

    with django_capture_on_commit_callbacks(execute=True):
        post_order(
            organizer_client,
            reorder_categories_url,
            [categories[1].pk, categories[0].pk, categories[2].pk, categories[3].pk],
        )
    with django_capture_on_commit_callbacks(execute=True):
        post_order(organizer_client, reorder_products_url, list(reversed(a)))
    with django_capture_on_commit_callbacks(execute=True):
        post_order(organizer_client, reorder_products_url, list(reversed(uncategorized)))

    # The widget response is cached for a few seconds in the event cache, which the reorder
    # endpoints clear, so the new order is visible on the very next request.
    assert widget_order(client, event) == [
        (None, list(reversed(uncategorized))),
        (categories[1].pk, b),
        (categories[0].pk, list(reversed(a))),
    ]


@pytest.mark.django_db
def test_public_shop_groups_match_organizer_list(organizer_client, event, products):
    """The organizer list and the shop agree on where uncategorized products are shown."""
    from eventyay.presale.views.event import get_grouped_products, product_group_by_category

    with scopes_disabled():
        shop = [
            (cat.pk if cat else None, [p.pk for p in group])
            for cat, group in product_group_by_category(get_grouped_products(event)[0])
        ]
    soup = BeautifulSoup(organizer_client.get(control_url(event, 'control:event.products')).content, 'lxml')
    organizer_rows = [int(row['data-dnd-id']) for row in soup.select('tbody[data-dnd-url] tr[data-dnd-id]')]
    assert [pk for _, group in shop for pk in group] == organizer_rows
