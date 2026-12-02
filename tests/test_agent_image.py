"""Fresh agent versions are resolved for each new box without touching Docker."""
from pathlib import Path
import unittest
from unittest.mock import Mock

from acf.agent_image import latest_agent_image
from acf.docker import DockerError


class LatestAgentImageTests(unittest.TestCase):
    def test_fresh_layer_installs_and_verifies_both_latest_clis_without_retagging_base(self):
        docker = Mock()
        expected = 'sha256:' + 'a' * 64
        captured = {}

        def build(*args, **kwargs):
            self.assertEqual(args[0], 'build')
            self.assertIn('--no-cache', args)
            self.assertNotIn('-t', args)
            self.assertNotIn('--tag', args)
            self.assertNotIn('--pull', args)
            self.assertIsNone(kwargs['timeout'])
            context = Path(args[-1])
            image_id = Path(args[args.index('--iidfile') + 1])
            self.assertNotIn(context, image_id.parents)
            self.assertEqual([file.name for file in context.iterdir()], ['Dockerfile'])
            source = (context / 'Dockerfile').read_text()
            self.assertTrue(source.startswith('FROM registry.example:5000/acf/runtime:custom\nUSER root\n'))
            self.assertIn('--prefer-online', source)
            self.assertIn('@openai/codex@latest', source)
            self.assertIn('@anthropic-ai/claude-code@latest', source)
            self.assertIn('&& codex --version && claude --version', source)
            self.assertNotIn('# syntax=', source)
            image_id.write_text(expected + '\n')
            captured.update(context=context, image_id=image_id)

        docker.run.side_effect = build
        self.assertEqual(latest_agent_image(docker, 'registry.example:5000/acf/runtime:custom'), expected)
        docker.run.assert_called_once()
        self.assertFalse(captured['context'].exists())
        self.assertFalse(captured['image_id'].exists())

    def test_each_request_builds_again_instead_of_reusing_previous_image(self):
        docker = Mock()
        expected = ['sha256:' + character * 64 for character in ('a', 'b')]
        builds = []

        def build(*args, **kwargs):
            image_id = Path(args[args.index('--iidfile') + 1])
            image_id.write_text(expected[len(builds)])
            builds.append(image_id)

        docker.run.side_effect = build
        self.assertEqual(latest_agent_image(docker, 'acf:local'), expected[0])
        self.assertEqual(latest_agent_image(docker, 'acf:local'), expected[1])
        self.assertEqual(docker.run.call_count, 2)
        self.assertNotEqual(builds[0], builds[1])

    def test_invalid_base_images_cannot_inject_dockerfile_instructions(self):
        docker = Mock()
        for base in ('', None, '--platform=linux/amd64', 'acf:local\nRUN touch /bad', 'acf:local AS extra'):
            with self.subTest(base=base), self.assertRaisesRegex(DockerError, 'image reference'):
                latest_agent_image(docker, base)
        docker.run.assert_not_called()

    def test_missing_or_malformed_image_id_never_returns_a_mutable_tag(self):
        for value in (None, '', 'acf:local', 'sha256:abc', 'sha256:' + 'g' * 64, b'\xff'):
            docker = Mock()
            paths = []

            def build(*args, **kwargs):
                path = Path(args[args.index('--iidfile') + 1])
                paths.append(path)
                if isinstance(value, bytes):
                    path.write_bytes(value)
                elif value is not None:
                    path.write_text(value)

            docker.run.side_effect = build
            with self.subTest(value=value), self.assertRaisesRegex(DockerError, 'image ID'):
                latest_agent_image(docker, 'acf:local')
            self.assertFalse(paths[0].parent.exists())

    def test_failed_install_does_not_fall_back_to_the_stale_base(self):
        docker = Mock()
        paths = []

        def build(*args, **kwargs):
            paths.append(Path(args[-1]))
            raise DockerError('npm registry unavailable')

        docker.run.side_effect = build
        with self.assertRaisesRegex(DockerError, 'npm registry unavailable'):
            latest_agent_image(docker, 'acf:local')
        docker.run.assert_called_once()
        self.assertFalse(paths[0].exists())


if __name__ == '__main__':
    unittest.main()
