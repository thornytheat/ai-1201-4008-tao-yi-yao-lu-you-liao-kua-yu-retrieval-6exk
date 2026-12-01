from pathlib import Path
from tempfile import TemporaryDirectory
import argparse
import json
import os
import sys

from .domain import FiringOperator, InputError
from .engine import FiringDesk, fixture_at, sample_actor


SAMPLE = 'sample_data/glaze_specs.json'


def read(path):
    if path == '-':
        return json.load(sys.stdin)
    return json.loads(Path(path).read_text(encoding='utf-8'))


def human_demo(sample):
    actor = sample_actor(sample)
    with TemporaryDirectory() as scratch:
        runtime = FiringDesk(Path(scratch)/'demonstration.sqlite', lambda:sample['clock'])
        startup = runtime.seed(sample)
        normal = runtime.decide(sample['request'], actor)
        preflight = runtime.diagnostics(sample['request'], actor)
        update = runtime.publish(sample['incident'])
        degraded = runtime.decide(sample['request'],actor)
        restored = runtime.rollback({'expected_cursor':update['cursor'], 'effective':sample['clock'],
                                     'generation':startup['generation']})
        resumed = runtime.decide(sample['request'],actor)
        return {'normal':normal,'diagnostics':preflight,'update':update,'degraded':degraded,
                'restored':restored,'resumed':resumed}


def review_demo(sample):
    """端到端演示改译批次裁定、晚到停用、部分放行与同单重试幂等。"""
    actor = sample_actor(sample)
    with TemporaryDirectory() as scratch:
        runtime = FiringDesk(Path(scratch)/'translation-review.sqlite', lambda:sample['clock'])
        runtime.seed(sample)
        deactivation = runtime.publish(sample['late_deactivation'])
        first = runtime.review_translations(sample['review'], actor)
        retry = runtime.review_translations(sample['review'], actor)
        single_retry = runtime.review_translations(
            {'orders': [order for order in sample['review']['orders']
                        if order['id'] == sample['expected']['released_ids'][0]]}, actor)
        return {'deactivation': deactivation, 'first_review': first,
                'retry_review': retry, 'single_order_retry': single_retry,
                'timeline': runtime.store.timeline()}


def options():
    cli = argparse.ArgumentParser(description='陶艺窑炉釉料跨语检索')
    cli.add_argument('--db', default=os.environ.get('DECISION_DB','state/decisions.sqlite'))
    cli.add_argument('--actor',default='operator',help='audit identity of the local operator')
    cli.add_argument('--role', action='append',default=[],help='repeat to supply authenticated roles')
    action = cli.add_subparsers(dest='command',required=True)
    for command in ('seed','demo'):
        action.add_parser(command).add_argument('--sample',default=SAMPLE)
    review_demo_parser = action.add_parser('review-demo')
    review_demo_parser.add_argument('--sample',default='sample_data/translation_reviews.json')
    for command in ('substitute','inspect','batch','publish','rollback','review-translations'):
        action.add_parser(command).add_argument('input',help='JSON file or - for standard input')
    action.add_parser('versions')
    return cli


def execute(args):
    if args.command=='demo':
        return human_demo(fixture_at(args.sample))
    if args.command=='review-demo':
        return review_demo(fixture_at(args.sample))
    engine = FiringDesk(args.db)
    actor = FiringOperator(args.actor,frozenset(args.role),True)
    if args.command == 'seed':
        return engine.seed(fixture_at(args.sample))
    if args.command == 'versions':
        return engine.store.timeline()
    body = read(args.input)
    paths = {'substitute':lambda:engine.decide(body,actor),'inspect':lambda:engine.diagnostics(body,actor),
             'batch':lambda:engine.batch(body,actor),'publish':lambda:engine.publish(body),
             'rollback':lambda:engine.rollback(body),
             'review-translations':lambda:engine.review_translations(body,actor)}
    return paths[args.command]()


def main():
    try:
        result = execute(options().parse_args())
    except (InputError, OSError, json.JSONDecodeError) as exc:
        print(json.dumps({'error':str(exc)},ensure_ascii=False),file=sys.stderr)
        return 2
    print(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
