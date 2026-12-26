"""Regression tests with temporary inputs and controlled extraction results."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import convert_incoming_pdfs as importer


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.src = root / 'incoming' / 'Example.pdf'
        self.out = root / 'content'
        self.dst = self.out / 'Example.md'
        self.src.parent.mkdir()
        self.out.mkdir()
        self.src.write_bytes(b'original input')
        self.body = '这是一份用于测试归档保护机制的虚构文档。' * 3
        self.enterContext(patch.object(importer, 'extract_text', return_value=(self.body, "stub")))
        self.enterContext(patch.object(importer, '_tesseract_available', return_value=False))

    def test_new_then_identical(self):
        self.assertTrue(importer.convert_one(self.src, self.out))
        self.assertFalse(self.src.exists())
        self.assertIn(self.body, self.dst.read_text(encoding='utf-8'))
        before = self.dst.stat()
        self.src.write_bytes(b'original input')
        self.assertFalse(importer.convert_one(self.src, self.out))
        self.assertEqual(before.st_ino, self.dst.stat().st_ino)
        self.assertFalse(self.src.exists())

    def test_collision_keeps_both(self):
        self.dst.write_bytes(b'edited version')
        with self.assertRaises(FileExistsError):
            importer.convert_one(self.src, self.out)
        self.assertEqual(self.src.read_bytes(), b'original input')
        self.assertEqual(self.dst.read_bytes(), b'edited version')
        self.assertEqual(list(self.out.iterdir()), [self.dst])

    def test_destination_symlink_refused(self):
        self.dst.symlink_to(self.src)
        with self.assertRaises(FileExistsError):
            importer.convert_one(self.src, self.out)
        self.assertTrue(self.dst.is_symlink())
        self.assertEqual(self.src.read_bytes(), b'original input')

    def test_write_failure_keeps_input(self):
        with patch.object(importer.os, 'fsync', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                importer.convert_one(self.src, self.out)
        self.assertTrue(self.src.exists())
        self.assertFalse(list(self.out.iterdir()))

    def test_input_changed_during_extraction(self):
        def changed(path):
            path.write_bytes(b'an updated source')
            return self.body, "stub"

        with patch.object(importer, 'extract_text', side_effect=changed):
            with self.assertRaises(OSError):
                importer.convert_one(self.src, self.out)
        self.assertEqual(self.src.read_bytes(), b'an updated source')
        self.assertFalse(self.dst.exists())

    def test_cli_reports_conflict(self):
        with patch.object(importer, 'INCOMING_ROOT', self.src.parent.parent), \
             patch.object(importer, 'SUBFOLDERS', ['incoming']):
            # The real output root lives outside the incoming directory.
            new_root = self.out / 'archive'
            target = new_root / 'incoming' / self.dst.name
            target.parent.mkdir(parents=True)
            target.write_bytes(b'previous edition')
            with patch.object(importer, 'CONTENT_ROOT', new_root):
                self.assertEqual(importer.main(), 1)
            self.assertEqual(target.read_bytes(), b'previous edition')
            self.assertTrue(self.src.exists())

    def test_low_cjk_retained(self):
        with patch.object(importer, 'extract_text', return_value=('字' * 29, 'stub')):
            with self.assertRaises(ValueError):
                importer.convert_one(self.src, self.out)
        self.assertTrue(self.src.exists())
        self.assertFalse(self.dst.exists())
