import unittest
from unittest.mock import AsyncMock, Mock, patch

import approval_server
from core.chameleon_data import normalize_chameleon_data, read_extracted_data
from core.justlo_bot import JustloBot, JustloConfig, SourceConversationChanged


class ChameleonContextTests(unittest.IsolatedAsyncioTestCase):
    def test_blank_profile_username_is_recovered_from_explicit_routes(self):
        result = normalize_chameleon_data({'client_information': {'username': ''}, 'fake_account': {'username': 'Crazy_LunaX'}, 'conversation': [
            {'sender': 'client', 'from': 'dani Buntschu', 'to': 'Crazy_LunaX', 'text': 'Hello'},
            {'sender': 'fake_account', 'from': 'Crazy_LunaX', 'to': 'dani Buntschu', 'text': 'Hi'},
        ]})
        self.assertEqual(result['client_profile']['Username'], 'dani Buntschu')
        self.assertEqual(result['fake_profile']['Username'], 'Crazy_LunaX')

    def test_conflicting_routes_do_not_guess_a_profile_identity(self):
        result = normalize_chameleon_data({'conversation': [
            {'sender': 'client', 'from': 'first', 'to': 'fake', 'text': 'Hello'},
            {'sender': 'client', 'from': 'other', 'to': 'fake', 'text': 'Hello'},
        ]})
        self.assertNotIn('Username', result['client_profile'])

    async def test_read_failure_raises_instead_of_returning_empty_context(self):
        page = Mock()
        button = AsyncMock()
        page.get_by_role.return_value = button
        payload = AsyncMock()
        payload.inner_text.return_value = '{broken'
        page.locator.return_value.last = payload
        with patch('core.chameleon_data.asyncio.sleep', new_callable=AsyncMock):
            with self.assertRaisesRegex(RuntimeError, 'current Chameleon conversation'):
                await read_extracted_data(page)
        self.assertEqual(payload.inner_text.await_count, 3)
        self.assertEqual(page.get_by_role.call_args.kwargs['name'], 'Chat')

    async def test_wrong_chat_with_overlapping_name_is_not_accepted(self):
        bot = JustloBot(JustloConfig(chameleon_chat='Justlo US'))
        page = Mock()
        combo = AsyncMock()
        combo.count.return_value = 1
        combo.first.inner_text = AsyncMock(return_value='Other Justlo US workspace')
        page.locator.return_value = combo
        self.assertFalse(await bot._is_chat_selected(page))

    async def test_json_reader_waits_for_matching_extraction(self):
        page = Mock()
        page.get_by_role.return_value = AsyncMock()
        payload = AsyncMock()
        payload.inner_text.side_effect = [
            '{"client":{"username":"stale"}}',
            '{"client":{"username":"current"}}',
        ]
        page.locator.return_value.last = payload

        def validate(data):
            if data["client_profile"]["Username"] != "current":
                raise ValueError("Stale profile")

        with patch("core.chameleon_data.asyncio.sleep", new_callable=AsyncMock):
            data = await read_extracted_data(page, validate=validate)
        self.assertEqual(data["client_profile"]["Username"], "current")
        self.assertEqual(payload.inner_text.await_count, 2)

    async def test_uk_reloads_extractor_after_a_mismatch_and_rechecks_source(self):
        bot = JustloBot(JustloConfig(platform="Justlo UK"))
        bot._wait_for_page_ready = AsyncMock()
        bot._get_tab1_html = AsyncMock(side_effect=["first capture", "fresh capture"])
        bot._paste_and_extract = AsyncMock()
        bot._conversation_sig = AsyncMock(return_value="stable")
        source = AsyncMock()
        source.evaluate.return_value = {"client": "Current  Client", "fake": "Persona"}
        workspace = AsyncMock()
        workspace.locator = Mock()
        workspace.locator.return_value.first.wait_for = AsyncMock()
        matched = {"client_profile": {"Username": "current client"}, "fake_profile": {"Username": "Persona"}}

        async def read(_page, *, validate):
            if not workspace.reload.await_count:
                try:
                    validate({**matched, "client_profile": {"Username": "stale"}})
                except ValueError as error:
                    raise RuntimeError("Read failed") from error
            validate(matched)
            return matched

        with patch("core.justlo_bot.read_extracted_data", side_effect=read):
            self.assertEqual(await bot._extract_current_conversation(source, workspace, "stable"), matched)
        workspace.reload.assert_awaited_once()
        self.assertEqual([call.args[1] for call in bot._paste_and_extract.await_args_list],
                         ["first capture", "fresh capture"])

        bot._conversation_sig.side_effect = ["stable", "changed"]
        bot._get_tab1_html = AsyncMock(return_value="capture from changing source")
        bot._paste_and_extract.reset_mock()
        with self.assertRaises(SourceConversationChanged):
            await bot._extract_current_conversation(source, workspace, "stable")
        bot._paste_and_extract.assert_not_awaited()

    async def test_uk_empty_first_contact_uses_live_client_only_with_matching_persona(self):
        bot = JustloBot(JustloConfig(platform="Justlo UK"))
        bot._wait_for_page_ready = AsyncMock()
        bot._get_tab1_html = AsyncMock(return_value="captured first contact")
        bot._paste_and_extract = AsyncMock()
        bot._conversation_sig = AsyncMock(return_value="stable")
        source = AsyncMock()
        source.evaluate.return_value = {
            "client": "Test. Client. UK", "fake": "Persona", "queue": "FASA: Team", "pendingRows": 0,
        }
        workspace = AsyncMock()

        async def extract(client_profile, fake_name, messages=None):
            payload = {
                "reply_type": "FC", "client_profile": client_profile,
                "fake_profile": {"Username": fake_name}, "messages": messages or [],
            }

            async def read(_page, *, validate):
                validate(payload)
                return payload

            with patch("core.justlo_bot.read_extracted_data", side_effect=read):
                return await bot._extract_current_conversation(source, workspace, "stable")

        result = await extract({}, "Persona")
        self.assertEqual(result["client_profile"]["Username"], "Test. Client. UK")
        with self.assertRaisesRegex(ValueError, "fake profile"):
            await extract({}, "Another persona")
        with self.assertRaisesRegex(ValueError, "client profile"):
            await extract({"Username": "Another client"}, "Persona")
        with self.assertRaisesRegex(ValueError, "client profile"):
            await extract({}, "Persona", [{"text": "Unexpected history"}])

    def test_fc_and_transcript_are_normalized_from_one_payload(self):
        result = normalize_chameleon_data({'message_type': 'FC', 'client_information': {'username': 'client'}, 'fake_account': {'username': 'fake'}, 'conversation': [{'sender': 'client', 'text': 'Hello'}, {'sender': 'fake_account', 'text': 'Hi'}]})
        self.assertEqual(result['reply_type'], 'FC')
        self.assertEqual(len(result['messages']), 2)

    def test_new_source_conversation_does_not_reuse_old_pending_card(self):
        old = {'id': 'old', 'platform': 'Linduu', 'status': 'pending', 'conversation_key': 'previous'}
        with patch.dict(approval_server._requests, {'old': old}, clear=True), patch.object(approval_server, '_persist_request_locked'):
            self.assertIsNone(approval_server._request_for_conversation_locked('Linduu', 'current'))
            self.assertEqual(old['status'], 'cancelled')

    def test_same_source_conversation_reuses_pending_card(self):
        old = {'id': 'old', 'platform': 'Linduu', 'status': 'pending', 'conversation_key': 'current'}
        with patch.dict(approval_server._requests, {'old': old}, clear=True):
            self.assertIs(approval_server._request_for_conversation_locked('Linduu', 'current'), old)
