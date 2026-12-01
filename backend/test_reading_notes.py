"""Reading notes regressions against an isolated in-memory database."""
import unittest
from unittest.mock import patch
import test_auth as auth_tests


class ReadingNotesTests(unittest.TestCase):
    setUp = auth_tests.AuthenticationTests.setUp
    tearDown = auth_tests.AuthenticationTests.tearDown
    login = auth_tests.AuthenticationTests.login

    def save_book(self):
        self.assertEqual(self.login().status_code, 200)
        self.catalog = patch('routes.get_book_info', side_effect=lambda isbn: {
            'isbn': isbn, 'title': 'A book', 'author': 'An author', 'image': ''})
        self.catalog.start()
        self.addCleanup(self.catalog.stop)
        response = self.client.post('/api/reading-list', headers=self.headers, json={'isbn': 'test-book'})
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()['note'], '')
        return '/api/reading-list/' + str(response.json()['id'])

    def test_note_persists_and_status_update_preserves_it(self):
        path = self.save_book()
        note = 'Loved this chapter!\nA quiet moment — café 🌼'
        response = self.client.patch(path, headers=self.headers, json={'note': note})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['note'], note)
        self.assertEqual(response.json()['reading_status'], 'want_to_read')
        self.assertEqual(self.client.patch(path, headers=self.headers, json={'reading_status': 'reading'}).json()['note'], note)
        self.db.expire_all()
        self.assertEqual(self.client.get('/api/reading-list').json()[0]['note'], note)
        self.assertEqual(self.client.patch(path, headers=self.headers, json={'note': ''}).json()['note'], '')
        self.assertEqual(self.client.get('/api/reading-list').json()[0]['reading_status'], 'reading')

    def test_validation_and_csrf(self):
        path = self.save_book()
        self.assertEqual(self.client.patch(path, headers=self.headers, json={'note': 'x' * 2000}).status_code, 200)
        for body in ({'note': 'x' * 2001}, {'note': None}, {}, {'note': '', 'reading_status': None}, {'other': 'value'}):
            self.assertEqual(self.client.patch(path, headers=self.headers, json=body).status_code, 422)
        self.assertEqual(self.client.patch(path, json={'note': 'blocked'}).status_code, 403)
        self.assertEqual(len(self.client.get('/api/reading-list').json()[0]['note']), 2000)

    def test_notes_are_private_to_owner(self):
        path = self.save_book()
        self.client.patch(path, headers=self.headers, json={'note': 'Private thoughts'})
        self.client.cookies.clear()
        self.assertEqual(self.client.patch(path, headers=self.headers, json={'note': 'blocked'}).status_code, 401)
        self.login({'sub': 'another-reader', 'email': 'another@gmail.com', 'email_verified': True, 'name': 'Another'})
        self.assertEqual(self.client.get('/api/reading-list').json(), [])
        self.assertEqual(self.client.patch(path, headers=self.headers, json={'note': 'blocked'}).status_code, 404)


if __name__ == '__main__':
    unittest.main()
