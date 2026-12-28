"""Offline integration regressions; real skill workers, no archive/model requests."""

import asyncio
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from textwrap import dedent
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from click.testing import CliRunner

from agents.sucher.coverage import _valid_summary
from agents.sucher.sucher import Sucher
from agents.sucher.tools import ToolRuntime
from config import OpenCodeConfig
from main import main


# This client runs through the real skill_worker entrypoint. Failures are part of
# the exported evidence, rather than mocked coverage states or fabricated APIs.
FAKE_SEQOUT = dedent('''\
    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser()
    parser.add_argument('--query')
    parser.add_argument('--db')
    parser.add_argument('--filter', action='append', default=[])
    parser.add_argument('--search-only', action='store_true')
    parser.add_argument('--max-pages', type=int)
    parser.add_argument('--accession')
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    records = []
    failed = False
    limited = args.max_pages is not None
    if args.query is not None:
        initial = Path(args.output).name == 'initial.jsonl'
        failed = args.query == 'source-failure' or (args.query == 'retry' and initial)
        ids = (['GSE90', 'GSE1'] if failed else
               ['GSE' + str(n) for n in range(1, 25)])
        if args.query == 'second-query':
            ids = ['GSE80']
        if args.query == 'project-failure':
            ids = ['GSE1', 'SRP999']
        if limited:
            ids = ids[:1]
        for start in range(0, len(ids), 7):
            records.append({
                'type': 'search_page',
                'url': 'https://seqout.example/search?page=' + str(start // 7 + 1),
                'data': {'results': [{'accession': acc} for acc in ids[start:start + 7]]},
            })
    else:
        failed = args.accession == 'SRP999'
        links = {'GSE1': ['SRP101'], 'SRP101': ['PRJNA201']}.get(args.accession, [])
        records.append({
            'type': 'project', 'accession': args.accession,
            'sections': {'project': {
                'status': 'failed' if failed else 'ok',
                'pages': [] if failed else [{
                    'url': 'https://seqout.example/project/' + args.accession,
                    'data': {'accession': args.accession, 'linked_accessions': links},
                }],
                **({'error': 'offline fixture source failure'} if failed else {}),
            }},
        })
    summary = {
        'type': 'summary',
        'status': 'partial' if failed else 'limited' if limited else 'complete',
        'query': args.query, 'archive': args.db,
        'filters': [value.split('=', 1) for value in args.filter],
        'search_only': args.search_only, 'search_limited': limited,
        'interrupted': False,
        'errors': ['offline fixture source failure'] if failed else [],
    }
    if args.query == 'invalid-summary':
        del summary['interrupted']
    records.append(summary)
    Path(args.output).write_text(''.join(json.dumps(record) + '\\n' for record in records))
    print(json.dumps({'argv': __import__('sys').argv[1:]}))
    raise SystemExit(1 if failed else 0)
''')


def response(content, calls=()):
    return SimpleNamespace(choices=[SimpleNamespace(
        finish_reason='tool_calls' if calls else 'stop',
        message=SimpleNamespace(content=content, refusal=None, tool_calls=list(calls)),
    )])


def tool_call(name, arguments, call_id='search'):
    return SimpleNamespace(id=call_id, function=SimpleNamespace(
        name=name, arguments=json.dumps(arguments),
    ))


class FullCollectionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runtime = ToolRuntime(workspace=self.root / 'evidence')
        self.runtime.skills_root = self.root / 'skills'
        for skill, script, source in [
            ('seqout-database', 'seqout.py', FAKE_SEQOUT),
            ('geo_database', 'search_geo_datasets.py', "print('helper help; pagination not certified')\n"),
        ]:
            directory = self.runtime.skills_root / skill
            (directory / 'scripts').mkdir(parents=True)
            (directory / 'SKILL.md').write_text('# Offline integration fixture\n')
            (directory / 'scripts' / script).write_text(source)
            self.runtime.read_skill(skill)

    async def test_rejected_new_page_cap_is_tracked_and_recovered_uncapped(self):
        await self.search('second-query')
        await self.runtime.complete_collection()
        self.assertEqual(self.runtime.coverage.snapshot()['status'], 'complete')
        result = json.loads(await self.runtime.execute('run_skill', json.dumps({
            'skill': 'seqout-database', 'script': 'scripts/seqout.py',
            'args': ['--query', 'normal', '--search-only', '--max-pages=5',
                     '--output', 'results/capped.jsonl'],
        })))
        self.assertFalse(result['ok'])
        self.assertEqual(self.runtime.coverage.snapshot()['status'], 'partial')
        completed = await self.runtime.complete_collection()
        self.assertEqual(completed['coverage']['status'], 'complete')
        calls = self.skill_arguments()
        recovery = next(args for args in calls if 'results/complete_search.jsonl' in args)
        self.assertNotIn('--max-pages', recovery)
        self.assertTrue({'GSE1', 'GSE24', 'GSE80', 'SRP101', 'PRJNA201'} <= self.exported_accessions())

    async def test_missing_output_is_assigned_and_failed_new_query_cannot_leave_complete_coverage(self):
        await self.search('second-query')
        await self.runtime.complete_collection()
        self.assertEqual(self.runtime.coverage.snapshot()['status'], 'complete')
        result = await self.runtime.run_skill('seqout-database', 'scripts/seqout.py', [
            '--query', 'source-failure', '--search-only',
        ])
        self.assertFalse(result['ok'])
        self.assertIn('--output', result['effective_args'])
        snapshot = self.runtime.coverage.snapshot()
        self.assertEqual(snapshot['status'], 'partial')
        self.assertEqual(len(snapshot['discovery']['queries']), 2)
        failed = next(q for q in snapshot['discovery']['queries'] if q['query'] == 'source-failure')
        self.assertEqual(failed['status'], 'partial')

    async def test_malformed_query_does_not_block_pending_enrichment(self):
        await self.search('project-failure', extra=['--filter', 'invalid'])
        result = await self.runtime.complete_collection()
        self.assertTrue(self.runtime.collection_pass_finished)
        self.assertTrue(result['query_errors'])
        attempted = {args[args.index('--accession') + 1] for args in self.skill_arguments() if '--accession' in args}
        self.assertTrue({'GSE1', 'SRP999', 'SRP101', 'PRJNA201'} <= attempted)
        self.assertIn('GSE1', self.exported_accessions())
        self.assertEqual(self.runtime.coverage.pending_accessions(), ['SRP999'])
        self.assertEqual(result['coverage']['status'], 'partial')

    async def test_unexpected_completion_failure_is_not_accepted_as_report(self):
        await self.search('second-query')
        with patch.object(self.runtime, 'complete_collection', new_callable=AsyncMock,
                          side_effect=RuntimeError('unexpected collection failure')):
            with self.assertRaisesRegex(RuntimeError, 'before all pending work'):
                await self.run_agent([response('Draft shortlist')])
        status = self.persisted('status.json')
        self.assertEqual(status['execution_status'], 'failed')
        self.assertFalse(status['collection_complete'])
        self.assertIsNone(status['response_file'])
        self.assertTrue((self.runtime.workspace / 'draft.md').is_file())
        self.assertFalse((self.runtime.workspace / 'response.md').exists())

    def reset_runtime(self, **options):
        self.runtime = ToolRuntime(workspace=self.root / options.pop('workspace_name', 'evidence'), **options)
        self.runtime.skills_root = self.root / 'skills'
        self.runtime.read_skill('seqout-database')
        self.runtime.read_skill('geo_database')

    async def search(self, query='retry', *, output='initial.jsonl', extra=()):
        return await self.runtime.run_skill('seqout-database', 'scripts/seqout.py', [
            '--query', query, '--search-only', '--output', 'results/' + output, *extra,
        ])

    def calls(self):
        path = self.runtime.workspace / 'tools.jsonl'
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def skill_arguments(self):
        return [json.loads(call['arguments'])['args'] for call in self.calls()
                if call['tool'] == 'run_skill']

    def exported_accessions(self):
        accessions = set()
        for path in self.runtime.workspace.glob('runs/*/results/*.jsonl'):
            for line in path.read_text().splitlines():
                record = json.loads(line)
                if record['type'] == 'project' and record['sections']['project']['status'] == 'ok':
                    accessions.add(record['accession'])
        return accessions

    def persisted(self, name):
        return json.loads((self.runtime.workspace / name).read_text())

    async def run_agent(self, responses, *, on_request=None):
        client = AsyncMock()
        client.__aenter__.return_value = client
        iterator = iter(responses)

        async def create(**kwargs):
            if on_request:
                on_request(kwargs)
            return next(iterator)

        client.chat.completions.create.side_effect = create
        config = OpenCodeConfig(api_key='offline-key', model='offline-model',
                                base_url='https://opencode.example/v1', plan='console', session_id='offline')
        agent = Sucher(config, runtime=self.runtime)

        async def verify_stub(prompt, draft):
            # These regressions test collection; real source verification has its own suite.
            from agents.verifier.inventory import collect_targets

            total = len(collect_targets(self.runtime.workspace, draft))
            return {'status': 'passed' if total else 'not_applicable', 'total': total,
                    'verified': total, 'all_verified': bool(total)}

        with patch.object(OpenCodeConfig, 'async_client', return_value=client), patch(
            'agents.sucher.sucher.Verifier',
        ) as verifier:
            verifier.return_value.run = AsyncMock(side_effect=verify_stub)
            result = await agent.run('Find datasets; rank only GSE1 in the report, export all evidence.')
        return agent, result, client

    async def test_unrequested_caps_rejected_before_spawn_in_both_spellings(self):
        for cap in (['--max-pages', '1'], ['--max-pages=1']):
            with self.subTest(cap=cap), patch(
                'agents.sucher.tools.asyncio.create_subprocess_exec', new_callable=AsyncMock,
            ) as spawn:
                with self.assertRaisesRegex(ValueError, 'explicit.*allow-partial-search'):
                    await self.search(extra=cap)
                spawn.assert_not_awaited()
        self.assertFalse((self.runtime.workspace / 'runs').exists())

    async def test_explicit_partial_consent_permits_real_capped_worker(self):
        self.reset_runtime(allow_partial_search=True)
        for index, cap in enumerate((['--max-pages', '1'], ['--max-pages=1'])):
            with self.subTest(cap=cap):
                result = await self.search('capped', output=f'cap{index}.jsonl', extra=cap)
                self.assertTrue(result['succeeded'], result)
                # Capped discovery is limited; missing enrichment makes the
                # independent overall collection status partial.
                self.assertEqual(result['coverage']['status'], 'partial')
                self.assertEqual(result['coverage']['discovery']['status'], 'limited')
                argv = json.loads(result['stdout'])['argv']
                self.assertTrue(all(arg in argv for arg in cap))
        self.assertEqual(self.runtime.coverage.pending_accessions(), ['GSE1'])

    async def test_plain_helper_has_no_implicit_skill_deadline(self):
        self.assertIsNone(self.runtime.skill_timeout)
        with patch('agents.sucher.tools.asyncio.wait_for', new_callable=AsyncMock) as wait_for:
            result = await self.runtime.run_skill(
                'geo_database', 'scripts/search_geo_datasets.py', ['--help'],
            )
        wait_for.assert_not_awaited()
        self.assertTrue(result['succeeded'], result)

    async def test_explicit_skill_deadline_reaches_wait_for(self):
        self.reset_runtime(skill_timeout=13.25)
        real_wait_for = asyncio.wait_for
        with patch('agents.sucher.tools.asyncio.wait_for', wraps=real_wait_for) as wait_for:
            result = await self.runtime.run_skill(
                'geo_database', 'scripts/search_geo_datasets.py', ['--help'],
            )
        self.assertTrue(result['succeeded'], result)
        self.assertEqual(wait_for.call_count, 1)
        self.assertEqual(wait_for.call_args.kwargs, {'timeout': 13.25})

    async def test_real_worker_retries_query_uncapped_preserves_all_ids_and_follows_links(self):
        selection = ['--db', 'geo', '--filter', 'organism=Homo sapiens',
                     '--filter', 'case_sensitive=True']
        initial = await self.search(extra=selection)
        self.assertFalse(initial['succeeded'])
        self.assertEqual(initial['coverage']['status'], 'partial')
        self.assertEqual(self.runtime.coverage.pending_accessions(), ['GSE1', 'GSE90'])
        await self.search('second-query', output='second.jsonl')
        result = await self.runtime.complete_collection()
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['attempted_queries'], 1)
        expected = {f'GSE{n}' for n in range(1, 25)} | {'GSE90', 'GSE80', 'SRP101', 'PRJNA201'}
        self.assertEqual(result['attempted_accessions'], len(expected))
        self.assertEqual(self.exported_accessions(), expected)
        args = self.skill_arguments()
        retry = next(arg for arg in args if '--query' in arg)
        self.assertNotIn('--max-pages', retry)
        self.assertFalse(any(arg.startswith('--max-pages=') for arg in retry))
        self.assertEqual(retry[retry.index('--query') + 1], 'retry')
        self.assertEqual(retry[retry.index('--db') + 1], 'geo')
        self.assertEqual([retry[i + 1] for i, arg in enumerate(retry) if arg == '--filter'],
                         ['organism=Homo sapiens', 'case_sensitive=True'])
        requested = [arg[arg.index('--accession') + 1] for arg in args if '--accession' in arg]
        self.assertEqual(set(requested), expected)
        self.assertEqual(len(requested), len(expected))
        coverage = self.persisted('coverage.json')
        self.assertEqual(coverage['status'], 'complete')
        self.assertEqual(len(coverage['discovery']['queries']), 2)
        self.assertTrue(all(q['status'] == 'complete' for q in coverage['discovery']['queries']))
        self.assertEqual(coverage['enrichment']['pending'], 0)
        self.assertEqual(coverage['enrichment']['completed'], len(expected))
        self.assertTrue(any(not issue['active'] for issue in coverage['issues']))
        for path in self.runtime.workspace.glob('runs/*/results/*.jsonl'):
            self.assertTrue(_valid_summary(json.loads(path.read_text().splitlines()[-1])))
        again = await self.runtime.complete_collection()
        self.assertEqual((again['attempted_queries'], again['attempted_accessions']), (0, 0))

    async def test_full_collection_resumes_previously_capped_query_without_cap(self):
        self.reset_runtime(allow_partial_search=True)
        await self.search('capped', extra=['--max-pages=1'])
        # Reopen durable evidence under the default full-collection policy.
        self.reset_runtime()
        result = await self.runtime.complete_collection()
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['attempted_queries'], 1)
        retry = next(args for args in self.skill_arguments() if '--query' in args)
        self.assertFalse(any(arg.partition('=')[0] == '--max-pages' for arg in retry))
        self.assertEqual(self.exported_accessions(),
                         {f'GSE{n}' for n in range(1, 25)} | {'SRP101', 'PRJNA201'})

    async def test_persistent_query_failure_is_partial_even_when_every_known_id_exported(self):
        await self.search('source-failure')
        result = await self.runtime.complete_collection()
        self.assertFalse(result['ok'])
        self.assertEqual(result['attempted_queries'], 1)
        coverage = self.persisted('coverage.json')
        self.assertEqual(coverage['enrichment']['pending'], 0)
        self.assertEqual(coverage['status'], 'partial')
        self.assertEqual(coverage['discovery']['status'], 'partial')
        self.assertEqual(coverage['enrichment']['status'], 'partial')
        self.assertTrue(any('source failure' in issue['message'] and issue['active']
                            for issue in coverage['issues']))

    async def test_persistent_project_failure_is_attempted_once_and_remains_pending(self):
        await self.search('project-failure')
        result = await self.runtime.complete_collection()
        self.assertFalse(result['ok'])
        self.assertEqual(result['attempted_queries'], 0)
        self.assertEqual(result['attempted_accessions'], 4)
        coverage = self.persisted('coverage.json')
        self.assertEqual(coverage['discovery']['status'], 'complete')
        self.assertEqual(coverage['enrichment']['pending_accessions'], ['SRP999'])
        self.assertEqual(coverage['enrichment']['failed_accessions'], ['SRP999'])
        attempts = [args for args in self.skill_arguments() if 'SRP999' in args]
        self.assertEqual(len(attempts), 1)

    async def test_model_early_draft_triggers_actual_collection_before_final(self):
        requests = []

        def observe_request(kwargs):
            requests.append(len(kwargs['messages']))
            if len(requests) == 3:
                self.assertEqual((self.runtime.workspace / 'draft.md').read_text(), 'Shortlist: GSE1')
                self.assertFalse((self.runtime.workspace / 'response.md').exists())
                self.assertEqual(self.runtime.coverage_summary()['status'], 'complete')
                messages = kwargs['messages']
                automatic = [m for m in messages if m.get('tool_calls') and
                             m['tool_calls'][0]['function']['name'] == 'complete_collection']
                self.assertEqual(len(automatic), 1)
                reply = next(m for m in messages if m.get('tool_call_id') == automatic[0]['tool_calls'][0]['id'])
                self.assertTrue(json.loads(reply['content'])['ok'])

        agent, result, client = await self.run_agent([
            response(None, [tool_call('run_skill', {
                'skill': 'seqout-database', 'script': 'scripts/seqout.py',
                'args': ['--query', 'retry', '--search-only', '--output', 'results/initial.jsonl'],
            })]),
            response('Shortlist: GSE1'), response('Final ranking: GSE1; all observed evidence exported.'),
        ], on_request=observe_request)
        self.assertEqual(client.chat.completions.create.await_count, 3)
        self.assertEqual(result, 'Final ranking: GSE1; all observed evidence exported.')
        self.assertEqual(self.exported_accessions(),
                         {f'GSE{n}' for n in range(1, 25)} | {'GSE90', 'SRP101', 'PRJNA201'})
        status = self.persisted('status.json')
        self.assertEqual(status['execution_status'], 'report_returned')
        self.assertEqual(status['coverage_status'], 'complete')
        self.assertTrue(status['collection_complete'])
        self.assertIsNone(agent.partial_reason)
        self.assertEqual((self.runtime.workspace / 'response.md').read_text(), result)
        self.assertEqual(sum(call['tool'] == 'complete_collection' for call in self.calls()), 1)

    async def test_repeated_final_after_persistent_failure_does_not_retry_forever(self):
        for query in ('source-failure', 'project-failure'):
            with self.subTest(query=query):
                self.reset_runtime(workspace_name=query)
                await self.search(query)
                agent, result, client = await self.run_agent([
                    response('Repeated final'), response('Repeated final'),
                ])
                self.assertTrue(result.startswith('# Workflow review'))
                self.assertTrue(result.endswith('Repeated final'))
                self.assertEqual((self.runtime.workspace / 'extraction-report.md').read_text(), 'Repeated final')
                self.assertEqual(client.chat.completions.create.await_count, 2)
                self.assertEqual(sum(call['tool'] == 'complete_collection' for call in self.calls()), 1)
                status = self.persisted('status.json')
                self.assertEqual(status['status'], 'partial')
                self.assertEqual(status['execution_status'], 'report_returned')
                self.assertEqual(status['coverage_status'], 'partial')
                self.assertFalse(status['collection_complete'])
                self.assertIn('does not mean exhaustive coverage', agent.partial_reason)
                self.assertEqual(status['reason'], agent.partial_reason)

    async def test_partial_opt_in_does_not_automatically_fetch_missing_ids(self):
        self.reset_runtime(allow_partial_search=True)
        await self.search('capped', extra=['--max-pages=1'])
        agent, _, client = await self.run_agent([response('Intentionally partial shortlist')])
        self.assertEqual(client.chat.completions.create.await_count, 1)
        self.assertEqual(self.exported_accessions(), set())
        self.assertEqual(self.runtime.coverage.pending_accessions(), ['GSE1'])
        self.assertFalse(any(call['tool'] == 'complete_collection' for call in self.calls()))
        self.assertIn('limited', agent.partial_reason)
        self.assertFalse(self.persisted('status.json')['collection_complete'])

    async def test_successful_process_with_invalid_summary_never_certifies_complete(self):
        result = await self.search('invalid-summary')
        self.assertTrue(result['succeeded'])
        self.assertEqual(result['coverage']['status'], 'partial')
        self.assertTrue(any('malformed summary' in issue['message']
                            for issue in result['coverage']['active_issues']))

    async def test_source_audit_other_paginated_clients_are_explicitly_untracked(self):
        result = await self.runtime.run_skill(
            'geo_database', 'scripts/search_geo_datasets.py', ['--query', 'ribosome', '--max-pages', '1'],
        )
        self.assertTrue(result['succeeded'])
        self.assertEqual(result['coverage']['status'], 'untracked')
        self.assertIn('not certified', result['coverage']['reason'])
        self.assertIn('successful exit is not exhaustive coverage', result['coverage']['reason'])
        self.assertEqual(self.runtime.coverage_summary()['status'], 'untracked')
        _, _, client = await self.run_agent([response('A report is not proof of collection')])
        self.assertEqual(client.chat.completions.create.await_count, 1)
        status = self.persisted('status.json')
        self.assertEqual(status['execution_status'], 'report_returned')
        self.assertEqual(status['coverage_status'], 'untracked')
        self.assertFalse(status['collection_complete'])
        self.assertEqual(status['coverage']['coverage_scope'], 'observed_seqout_queries')
        self.assertEqual(status['coverage']['biological_verification'], 'not_assessed')

    async def test_unknown_tool_does_not_produce_certified_coverage(self):
        result = json.loads(await self.runtime.execute('unknown_source', '{}'))
        self.assertFalse(result['ok'])
        self.assertEqual(self.runtime.coverage_summary()['status'], 'untracked')
        await self.run_agent([response('No tracked source evidence')])
        self.assertFalse(self.persisted('status.json')['collection_complete'])


class FullCollectionCliTests(unittest.TestCase):
    def invoke(self, options):
        with patch('main.get_config_llm') as config, patch('main.Sucher') as sucher, patch(
            'main.ToolRuntime',
        ) as runtime:
            sucher.return_value.run = AsyncMock(return_value='Offline report')
            sucher.return_value.partial_reason = None
            result = CliRunner().invoke(main, ['--prompt', 'Find datasets', *options])
        self.assertEqual(result.exit_code, 0, result.output)
        return result, config, sucher, runtime

    def test_default_cli_does_not_opt_in_or_add_deadlines(self):
        _, config, sucher, runtime = self.invoke([])
        runtime.assert_not_called()
        sucher.assert_called_once_with(config.return_value, progress=True, progress_interval=30.0)

    def test_cli_partial_consent_and_custom_deadlines_are_forwarded(self):
        _, config, sucher, runtime = self.invoke([
            '--allow-partial-search', '--skill-timeout', '123.5', '--timeout', '456.25',
        ])
        runtime.assert_called_once_with(allow_partial_search=True, skill_timeout=123.5)
        sucher.assert_called_once_with(config.return_value, runtime=runtime.return_value, timeout=456.25,
                                       progress=True, progress_interval=30.0)

    def test_cli_skill_deadline_alone_does_not_authorize_caps(self):
        _, config, sucher, runtime = self.invoke(['--skill-timeout', '90'])
        runtime.assert_called_once_with(allow_partial_search=False, skill_timeout=90.0)
        sucher.assert_called_once_with(config.return_value, runtime=runtime.return_value,
                                       progress=True, progress_interval=30.0)

    def test_cli_partial_consent_alone_keeps_unlimited_deadlines(self):
        _, config, sucher, runtime = self.invoke(['--allow-partial-search'])
        runtime.assert_called_once_with(allow_partial_search=True, skill_timeout=None)
        sucher.assert_called_once_with(config.return_value, runtime=runtime.return_value,
                                       progress=True, progress_interval=30.0)

    def test_cli_rejects_nonpositive_deadlines_before_model_configuration(self):
        for flag in ('--timeout', '--skill-timeout'):
            for value in ('0', '-1'):
                with self.subTest(flag=flag, value=value), patch('main.get_config_llm') as config:
                    result = CliRunner().invoke(main, ['--prompt', 'test', flag, value])
                    self.assertEqual(result.exit_code, 2)
                    config.assert_not_called()

    def test_partial_reason_is_warned_on_stderr(self):
        with patch('main.get_config_llm'), patch('main.Sucher') as sucher:
            sucher.return_value.run = AsyncMock(return_value='Partial offline report')
            sucher.return_value.partial_reason = 'Collection coverage is partial: source failure'
            result = CliRunner().invoke(main, ['--prompt', 'Find datasets'])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(result.stdout, 'Partial offline report\n')
        self.assertIn('Warning: Partial report', result.stderr)
        self.assertIn('source failure', result.stderr)

    def test_agent_and_runtime_default_deadlines_are_unlimited(self):
        with TemporaryDirectory() as directory:
            runtime = ToolRuntime(workspace=Path(directory))
            self.assertFalse(runtime.allow_partial_search)
            self.assertIsNone(runtime.skill_timeout)
            self.assertIsNone(Sucher(Mock(spec=OpenCodeConfig), runtime=runtime).timeout)


if __name__ == '__main__':
    unittest.main()
