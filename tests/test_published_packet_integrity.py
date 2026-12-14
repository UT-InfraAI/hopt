"""Offline packet gates: missing bindings cannot silently downgrade published assessment evidence."""
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from hopt import evidence_package as evidence, v3_eval


class PublishedPacketIntegrityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / 'source'
        (self.source / 'work').mkdir(parents=True)
        (self.source / 'work/run.sh').write_bytes(b'#!/bin/sh\necho /Users/original/vanilla\n')
        (self.source / 'work/run.sh').chmod(0o755)
        self.public = self.root / 'published'
        self.public.mkdir()
        evidence.publish(self.source, None, self.public)
        (self.public / 'report.json').write_text('{"finding":{"title":"original"}}\n')
        self.serial = 0

    def packet(self, kind='group', seal=True):
        self.serial += 1
        root = self.root / f'packet-{self.serial}'
        ident, listing = ('F001', 'listing.json') if kind == 'group' else ('A001', 'items.json')
        evidence.copy_published(self.public, root / ident)
        (root / listing).write_text(json.dumps([{'id': ident}]) + '\n')
        if seal:
            evidence.seal_packet(root, listing)
        return root, ident, listing

    def invoke(self, root, kind, callback=None):
        result = ({'groups': [{'id': 'M001', 'mechanism': 'm', 'findings': ['F001'], 'rationale': 'r'}]}
                  if kind == 'group' else
                  {'verdicts': [{'id': 'A001', 'verdict': 'correct', 'why': 'w', 'evidence': []}]})

        def answer(*args, **kwargs):
            if callback:
                callback()
            return result

        with patch('hopt.agents.ask', side_effect=answer) as ask:
            try:
                function = v3_eval.group_packet if kind == 'group' else v3_eval.judge_packet
                return function(root, self.root / f'session-{self.serial}')
            finally:
                self.calls = ask.call_count

    def test_valid_packets_preserve_bytes_ids_and_repeat_without_rebinding(self):
        source = evidence.file_manifest(self.public)
        for kind in ('group', 'audit'):
            with self.subTest(kind=kind):
                root, ident, listing = self.packet(kind)
                seal = (root / evidence.PACKET_MANIFEST).read_bytes()
                expected = {'F001': 'M001'} if kind == 'group' else {
                    'A001': {'by': 'codex-astra', 'verdict': 'correct', 'why': 'w', 'evidence': []}}
                self.assertEqual(self.invoke(root, kind), expected)
                self.assertEqual(self.invoke(root, kind), expected)
                evidence.seal_packet(root, listing)
                self.assertEqual((root / evidence.PACKET_MANIFEST).read_bytes(), seal)
                self.assertEqual(evidence.verify_published_children(root), [])
                self.assertEqual(evidence.file_manifest(root / ident), source)

    def test_missing_child_or_manifest_is_refused_before_agents(self):
        for kind in ('group', 'audit'):
            for remove_child in (False, True):
                with self.subTest(kind=kind, remove_child=remove_child):
                    root, ident, _ = self.packet(kind)
                    if remove_child:
                        shutil.rmtree(root / ident)
                    else:
                        (root / ident / evidence.MANIFEST).unlink()
                    with self.assertRaises(evidence.EvidenceError):
                        self.invoke(root, kind)
                    self.assertEqual(self.calls, 0)

    def test_missing_child_or_manifest_is_refused_after_agents(self):
        for kind in ('group', 'audit'):
            for remove_child in (False, True):
                with self.subTest(kind=kind, remove_child=remove_child):
                    root, ident, _ = self.packet(kind)

                    def remove():
                        if remove_child:
                            shutil.rmtree(root / ident)
                        else:
                            (root / ident / evidence.MANIFEST).unlink()

                    with self.assertRaisesRegex(evidence.EvidenceError, 'after '):
                        self.invoke(root, kind, remove)
                    self.assertEqual(self.calls, 1)
                    output = 'proposed-map.json' if kind == 'group' else 'independent-verdicts.json'
                    self.assertFalse((root / output).exists())

    def test_manifest_replacement_is_refused_even_when_its_parts_still_verify(self):
        root, ident, _ = self.packet()
        manifest = root / ident / evidence.MANIFEST
        manifest.chmod(0o644)
        manifest.write_text(json.dumps(json.loads(manifest.read_text()), separators=(',', ':')))
        self.assertEqual(evidence.verify_published(root / ident), [])
        with self.assertRaisesRegex(evidence.EvidenceError, 'differs from its evidence seal'):
            self.invoke(root, 'group')
        self.assertEqual(self.calls, 0)

    def test_extra_child_and_root_input_are_refused(self):
        for extra in ('F002', 'unbound-notes.md'):
            with self.subTest(extra=extra):
                root, _, _ = self.packet()
                if extra == 'F002':
                    evidence.copy_published(self.public, root / extra)
                else:
                    (root / extra).write_text('unbound input')
                with self.assertRaisesRegex(evidence.EvidenceError, 'unexpected'):
                    self.invoke(root, 'group')
                self.assertEqual(self.calls, 0)

    def test_removing_both_listing_entry_and_child_does_not_change_expected_set(self):
        root, ident, listing = self.packet()
        shutil.rmtree(root / ident)
        (root / listing).write_text('[]')
        with self.assertRaisesRegex(evidence.EvidenceError, 'differs from its evidence seal'):
            self.invoke(root, 'group')
        self.assertEqual(self.calls, 0)

    def test_listing_or_report_change_during_agent_is_refused(self):
        for kind in ('group', 'audit'):
            for report in (False, True):
                with self.subTest(kind=kind, report=report):
                    root, ident, listing = self.packet(kind)
                    target = root / ident / 'report.json' if report else root / listing

                    def change():
                        target.chmod(0o644)
                        target.write_bytes(target.read_bytes() + b'\n')

                    with self.assertRaisesRegex(evidence.EvidenceError, 'after '):
                        self.invoke(root, kind, change)

    def test_seal_cannot_be_changed_during_agent_even_to_a_new_valid_binding(self):
        root, ident, listing = self.packet()

        def reseal():
            report = root / ident / 'report.json'
            report.chmod(0o644)
            report.write_text('{"finding":{"title":"replacement"}}')
            (root / evidence.PACKET_MANIFEST).unlink()
            evidence.seal_packet(root, listing)
            self.assertEqual(evidence.verify_published_children(root), [])

        with self.assertRaisesRegex(evidence.EvidenceError, 'after grouping: packet evidence seal changed'):
            self.invoke(root, 'group', reseal)

    def test_unsealed_legacy_or_deleted_seal_never_silently_bypasses_binding(self):
        for kind in ('group', 'audit'):
            for legacy in (False, True):
                with self.subTest(kind=kind, legacy=legacy):
                    root, _, _ = self.packet(kind, seal=not legacy)
                    if not legacy:
                        (root / evidence.PACKET_MANIFEST).unlink()
                    with self.assertRaisesRegex(evidence.EvidenceError, 'seal missing or invalid'):
                        self.invoke(root, kind)
                    self.assertEqual(self.calls, 0)
                    self.assertFalse((root / evidence.PACKET_MANIFEST).exists())

    def test_explicit_sealing_refuses_to_replace_a_prior_binding(self):
        root, ident, listing = self.packet()
        seal = (root / evidence.PACKET_MANIFEST).read_bytes()
        report = root / ident / 'report.json'
        report.chmod(0o644)
        report.write_text('{}')
        with self.assertRaises(evidence.EvidenceError):
            evidence.seal_packet(root, listing)
        self.assertEqual((root / evidence.PACKET_MANIFEST).read_bytes(), seal)

    def test_symlink_child_is_refused_without_following_it(self):
        root, ident, _ = self.packet()
        shutil.rmtree(root / ident)
        (root / ident).symlink_to(self.public, target_is_directory=True)
        with self.assertRaisesRegex(evidence.EvidenceError, 'symlink'):
            self.invoke(root, 'group')
        self.assertEqual(self.calls, 0)

    def test_invalid_listings_and_manifest_shapes_fail_explicitly(self):
        for listing_value in ({}, [{'id': 'F001'}, {'id': 'F001'}], [{'id': '../published'}]):
            with self.subTest(listing=listing_value):
                root, _, listing = self.packet(seal=False)
                (root / listing).write_text(json.dumps(listing_value))
                with self.assertRaisesRegex(evidence.EvidenceError, 'listing missing or invalid'):
                    evidence.seal_packet(root, listing)
        root, ident, _ = self.packet()
        manifest = root / ident / evidence.MANIFEST
        manifest.chmod(0o644)
        manifest.write_text('{"parts":[]}')
        with self.assertRaisesRegex(evidence.EvidenceError, 'invalid published evidence'):
            self.invoke(root, 'group')


if __name__ == '__main__':
    unittest.main()
