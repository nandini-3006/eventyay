"""Rooms (Talk → Schedule → Rooms) use the shared left drag handle and reorder page-safely (issue #8551)."""

import pytest
from bs4 import BeautifulSoup
from django.test import Client
from django.urls import reverse
from django_scopes import scope

from eventyay.base.models import Room, User


pytestmark = pytest.mark.django_db


@pytest.fixture
def orga_client(client: Client, user: User, team) -> Client:
    team.can_change_event_settings = True
    team.can_change_submissions = True
    team.save()
    client.force_login(user)
    return client


@pytest.fixture
def rooms(event):
    with scope(event=event):
        return [
            Room.objects.create(event=event, name=f'Room {i}', position=i, sorting_priority=i + 1) for i in range(4)
        ]


def list_url(event):
    return reverse('orga:schedule.rooms.list', kwargs={'organizer': event.organizer.slug, 'event': event.slug})


def room_order(event):
    with scope(event=event):
        return list(
            Room.objects.filter(event=event, deleted=False)
            .order_by('position')
            .values_list('pk', 'position', 'sorting_priority')
        )


def test_room_list_uses_shared_left_drag_handle(orga_client, event, rooms):
    soup = BeautifulSoup(orga_client.get(list_url(event)).content.decode(), 'lxml')
    rows = soup.select('tbody[dragsort-url] tr[dragsort-id]')
    assert [row['dragsort-id'] for row in rows] == [str(r.pk) for r in rooms]
    for row in rows:
        handle = row.find('td').select_one('button.dragsort-handle.dragsort-button')
        assert handle is not None, 'the handle must be in the first (left) cell'
        assert handle['aria-label'].startswith('Move room')
    assert not soup.select('.fa-arrows')


def test_room_list_shows_disabled_handle_while_custom_sorted(orga_client, event, rooms):
    soup = BeautifulSoup(orga_client.get(list_url(event), {'sort': 'name'}).content.decode(), 'lxml')
    assert soup.select_one('tbody[dragsort-url]') is None
    assert soup.select('tr[dragsort-id] td:first-child .dragsort-handle.disabled')


def test_room_reorder_on_second_page_keeps_first_page(orga_client, event, rooms):
    soup = BeautifulSoup(orga_client.get(list_url(event), {'page_size': 2, 'page': 2}).content.decode(), 'lxml')
    visible = [int(row['dragsort-id']) for row in soup.select('tr[dragsort-id]')]
    assert visible == [rooms[2].pk, rooms[3].pk]

    response = orga_client.post(list_url(event), {'order': f'{rooms[3].pk},{rooms[2].pk}'})

    assert response.status_code == 200
    # Positions stay contiguous and sorting_priority (used by the video component) follows them.
    assert room_order(event) == [
        (rooms[0].pk, 0, 1),
        (rooms[1].pk, 1, 2),
        (rooms[3].pk, 2, 3),
        (rooms[2].pk, 3, 4),
    ]


@pytest.mark.parametrize('order', ['{a},{a}', '{a},999999', 'x'])
def test_invalid_room_orders_are_rejected(orga_client, event, rooms, order):
    before = room_order(event)
    response = orga_client.post(list_url(event), {'order': order.format(a=rooms[0].pk)})
    assert response.status_code in (400, 404)
    assert room_order(event) == before
