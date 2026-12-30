import os
import runpy
import unittest
from unittest.mock import AsyncMock, Mock, patch

from song_lookup import SongLookup


class SongCommandTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        # Register commands locally; never connect to Discord or read secrets.
        with patch.dict(os.environ, {'DISCORD_TOKEN': 'test', 'BOT_DEVELOPER_ID': '1'}), \
                patch('discord.Client.run'), patch('dotenv.load_dotenv'):
            cls.namespace = runpy.run_path('bot.py', run_name='bot_test')
        cls.command = cls.namespace['tree'].get_command('곡검색')

    def setUp(self):
        self.index = SongLookup([{
            'title': 'Magical Flavor', 'artist': 'Artist', 'imageName': 'cover.png',
            'sheets': [{'type': 'dx', 'difficulty': 'master',
                        'internalLevelValue': 13.2, 'regions': {'intl': True}}],
        }], [])
        self.command.callback.__globals__['_song_lookup'] = self.index

    def test_command_options(self):
        song, difficulty = self.command.parameters
        self.assertEqual(song.display_name, '곡')
        self.assertTrue(song.autocomplete)
        self.assertEqual(difficulty.display_name, '난이도')
        self.assertEqual(len(difficulty.choices), 5)

    def test_analysis_commands_are_retired(self):
        commands = {command.name for command in self.namespace['tree'].get_commands()}
        self.assertTrue({'곡검색', '겜플라이브'} <= commands)
        self.assertTrue(commands.isdisjoint({'목표설정', '구간확인', '영상분석', '라이브분석', '라이브분석-게스트토글'}))
        self.assertNotIn('get_analysis', self.namespace)

    async def test_search_sends_embed_without_reroll_and_explains_fallback(self):
        interaction = Mock(edit_original_response=AsyncMock(), delete_original_response=AsyncMock())
        interaction.response.send_message = AsyncMock()
        option = self.index.autocomplete('magical')[0]
        await self.command.callback(interaction, option['value'], 'remaster')
        payload = interaction.response.send_message.call_args.kwargs
        self.assertEqual([button.label for button in payload['view'].children], ['노트 배점','별명 추가'])
        embed = payload['embed']
        self.assertIn('Magical Flavor', embed.title)
        self.assertEqual(embed.fields[0].name, 'MASTER 13.2')
        self.assertTrue(embed.fields[0].value)
        self.assertIn('Re:MASTER', embed.description)
        self.assertIn('[DX] 13.2', embed.fields[0].value)

    async def test_note_button_displays_selected_sheet_and_missing_data_message(self):
        chart = {'title': 'Song', 'artist': 'Artist', 'imageName': 'cover.png'}
        sheet = {'type': 'dx', 'difficulty': 'master', 'internalLevelValue': 13.2,
                 'noteCounts': {'tap': 995, 'hold': 0, 'slide': 0, 'touch': 0, 'break': 1}}
        view = self.namespace['SongResultView'](user_id=1, current_chart=chart, current_p1_sheet=sheet)
        interaction = Mock(edit_original_response=AsyncMock(), delete_original_response=AsyncMock())
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()
        await view.note_scores.callback(interaction)
        payload = interaction.edit_original_response.call_args.kwargs
        interaction.delete_original_response.assert_not_called()
        self.assertTrue(payload['attachments'][0].fp.read().startswith(b'\x89PNG'))
        sheet.pop('noteCounts')
        interaction.response.send_message = AsyncMock()
        await view.note_scores.callback(interaction)
        interaction.response.send_message.assert_awaited_once_with("노트 수 데이터가 없습니다.", ephemeral=True)

    async def test_reroll_updates_note_button_and_two_player_charts(self):
        first = {'title': 'Before', 'artist': 'A', 'imageName': 'before.png'}
        second = {'title': 'After', 'artist': 'A', 'imageName': 'after.png'}
        sheet = {'type': 'std', 'difficulty': 'master', 'internalLevelValue': 13.0,
                 'noteCounts': {'tap': 100, 'hold': 0, 'slide': 0, 'touch': None, 'break': 1}}
        p2 = {**sheet, 'difficulty': 'expert'}
        view = self.namespace['RandomSongResultView'](user_id=1, results=[second],
                    current_chart=first, current_p1_sheet=sheet, current_p2_sheet=None)
        self.assertIn('노트 배점', [b.label for b in view.children])
        self.assertEqual([b.label for b in view.children], ['다시 뽑기', '노트 배점'])
        interaction = Mock(edit_original_response=AsyncMock(), delete_original_response=AsyncMock())
        interaction.response.edit_message = AsyncMock()
        interaction.response.send_message = AsyncMock()
        with patch.dict(self.namespace['make_song_embed'].__globals__,
                        {'choose_chart': Mock(return_value=(second, sheet, p2))}):
            await view.reroll.callback(interaction)
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()
        with patch('maimai_image.note_image', return_value=b'png') as render:
            await view.note_scores.callback(interaction)
        files = interaction.edit_original_response.call_args.kwargs['attachments']
        self.assertEqual([f.filename for f in files], ['notes-1P.png','notes-2P.png'])
        self.assertEqual([call.args for call in render.call_args_list], [(second,sheet),(second,p2)])

    def test_shared_song_embed_keeps_design_and_shows_constants_below_selection(self):
        chart = {'title': 'Song', 'artist': 'A', 'imageName': 'cover.png',
                 'sheets': [{'type': 'dx', 'difficulty': 'basic', 'internalLevelValue': 5.0},
                            {'type': 'dx', 'difficulty': 'master', 'internalLevelValue': 14.6},
                            {'type': 'std', 'difficulty': 'master', 'internalLevelValue': 14.3}]}
        selected = chart['sheets'][1]
        embed = self.namespace['make_song_embed'](chart, selected, None)
        self.assertEqual(embed.description, 'A')
        self.assertEqual(embed.fields[0].name, 'MASTER 14.6')
        self.assertIsNone(embed.footer.text)
        self.assertEqual(embed.fields[0].value, '[DX] 5.0 / 14.6\n[ST] 14.3')
        self.assertIsNone(embed.thumbnail.url)

    async def test_unique_manual_text_is_resolved(self):
        interaction = Mock(edit_original_response=AsyncMock(), delete_original_response=AsyncMock())
        interaction.response.send_message = AsyncMock()
        await self.command.callback(interaction, 'Magical Flavor')
        payload = interaction.response.send_message.call_args.kwargs
        self.assertIn('Magical Flavor',payload['embed'].title)


if __name__ == '__main__':
    unittest.main()
