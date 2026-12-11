"""Local netlist inspection and circuit reviews."""
import argparse
import json
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory

from .config import Settings
from .datasheets import Datasheets
from .db import Store, identifier
from .engine import Engine
from .parser import parse_netlist
from .provider import ProviderError, Providers, estimate_cost
from .security import create_user


def main():
    parser = argparse.ArgumentParser(description='DiodeBug circuit review')
    sub = parser.add_subparsers(dest='command', required=True)
    inspect = sub.add_parser('inspect', help='Inspect a netlist without a model')
    inspect.add_argument('netlist', type=Path)
    review = sub.add_parser('review', help='Review a netlist with your configured provider')
    review.add_argument('netlist', type=Path)
    review.add_argument('--model')
    review.add_argument('--description', default='')
    review.add_argument('--output', type=Path, default=Path('diodebug-report'))
    args = parser.parse_args()
    try:
        raw = args.netlist.read_bytes()
        graph = parse_netlist(raw)
        if args.command == 'inspect':
            print(f"{graph['source_format']}: {len(graph['components'])} components, {len(graph['nets'])} nets")
            return

        if args.output.exists():
            raise ValueError('Choose an output directory that does not already exist.')
        with TemporaryDirectory(prefix='diodebug-review-') as scratch:
            from dataclasses import replace
            settings = replace(Settings.load(), data_dir=Path(scratch))
            if settings.hosted or settings.free_beta:
                raise ValueError('Configure the CLI for local use.')
            configuration = settings.review_settings(settings.backend, args.model)
            store = Store(settings.data_dir)
            provider = Providers(settings, store)
            if not provider.ready():
                raise ValueError('Configure an API key for the selected provider.')
            info = provider.model_info(configuration['model'], backend=settings.backend)
            owner = create_user(store, 'local@diodebug.invalid', secrets.token_urlsafe(32))
            rid = store.create(args.netlist.name, args.description, raw, graph, configuration,
                               estimate_cost(graph, info, configuration), user_id=owner)
            store.queue(rid, ('ready',))
            store.claim(identifier())
            Engine(store, provider, Datasheets(store, provider)).run(rid)
            result = store.review(rid)
            if result['status'] != 'completed':
                raise ValueError(result.get('error') or 'The review did not complete.')
            report = (store.folder(rid) / 'report.md').read_bytes()
            args.output.mkdir()
            (args.output / 'report.md').write_bytes(report)
            (args.output / 'report.json').write_text(
                json.dumps(result['final'], ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
            print(args.output / 'report.md')
    except (OSError, ValueError, ProviderError) as error:
        parser.exit(1, f'{error}\n')


if __name__ == '__main__':
    main()
