"""v1.12.45 PostgreSQL JSONB 单条原子 UNION+JOIN 索引查询回归测试。"""

import json
import unittest
from unittest.mock import MagicMock, patch

from test_qboptimizerplus_v1121 import ROOT
from test_qboptimizerplus_v11230 import ContentCase

try:
    import sqlalchemy as sa
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.orm import Query, Session, declarative_base
except ModuleNotFoundError:
    sa = None


@unittest.skipUnless(sa, 'ORM 查询测试需要 SQLAlchemy')
class V11245PostgresUnionQueryTests(ContentCase):
    """验证 PostgreSQL JSONB 拆分 UNION+JOIN 查询语义等价且不引入额外连接开销。"""

    def setUp(self):
        super().setUp()

        class Transfer(declarative_base()):
            __tablename__ = 'transferhistory'
            id = sa.Column(sa.Integer, primary_key=True)
            tmdbid = sa.Column(sa.Integer)
            dest = sa.Column(sa.String)
            dest_fileitem = sa.Column(sa.JSON)

        self.model = Transfer
        self.modules['app.db.models.transferhistory'].TransferHistory = Transfer
        self.statements = []

    def postgres(self, column_type, rows):
        engine = MagicMock(url='postgresql://localhost/test')
        engine.dialect.name = 'postgresql'
        probe = engine.connect.return_value.__enter__.return_value.execute
        probe.return_value.scalar.return_value = column_type
        self.modules['app.db'].ScopedSession = lambda: Session(bind=engine)

        def execute(query):
            self.statements.append(query.statement.compile(dialect=postgresql.dialect()))
            self.clock.sleep(1)
            return rows

        mock = patch.object(Query, 'all', autospec=True, side_effect=execute)
        mock.start()
        self.addCleanup(mock.stop)
        return engine, probe

    def test_v11245_version_and_package_manifest(self):
        self.assertTrue(tuple(map(int, self.p.plugin_version.split('.'))) >= (1, 12, 45))
        pkg = json.loads((ROOT / 'package.v2.json').read_text(encoding='utf-8'))
        plugin = pkg['QbOptimizerPlus']
        self.assertEqual(plugin['version'], self.p.plugin_version)
        self.assertEqual(next(iter(plugin['history'])), 'v1.12.45')
        self.assertIn('v1.12.44', plugin['history'])

    def test_pg_jsonb_uses_single_statement_union_join_for_index_scans(self):
        row = self.model(id=1)
        engine, _ = self.postgres('jsonb', [row])
        self.assertEqual(self.p._query_content_transfers([42, 99]), [row])
        engine.connect.return_value.execution_options.assert_not_called()
        self.assertEqual(len(self.statements), 1)
        sql = str(self.statements[0])
        self.assertEqual(sql.count('UNION'), 2)
        self.assertIn('JOIN', sql)
        self.assertIn('SELECT DISTINCT', sql)
        for fragment in ('transferhistory.tmdbid IN', 'strpos(transferhistory.dest,', 'jsonb_typeof(', 'NOT IN'):
            self.assertIn(fragment, sql)

    def test_pg_json_column_keeps_raw_json_predicate_without_union(self):
        raw = '{"path":"/same"}'
        self.postgres('json', [(self.model(id=2, dest='/same', dest_fileitem={'path': '/same'}), raw)])
        rows = self.p._query_content_transfers([42])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['dest_fileitem'], raw)
        self.assertEqual(len(self.statements), 1)
        sql = str(self.statements[0])
        self.assertNotIn('UNION', sql)
        self.assertIn('json_each', sql)

    def test_pg_jsonb_large_batches_keep_two_branch_union_and_separate_anomalous_scan(self):
        rows = [self.model(id=1), self.model(id=2)]
        self.postgres('jsonb', rows)
        ids = list(range(5001))
        with patch.object(sa.orm, 'Session', return_value=Session()):
            result = self.p._query_content_transfers(ids)
        self.assertEqual([r.id for r in result], [1, 2])
        self.assertEqual(len(self.statements), 3)
        self.assertEqual(str(self.statements[0]).count('UNION'), 1)
        self.assertEqual(str(self.statements[1]).count('UNION'), 1)
        self.assertNotIn('UNION', str(self.statements[2]))
        self.assertIn('strpos(transferhistory.dest,', str(self.statements[2]))
        self.assertNotIn('strpos(transferhistory.dest,', str(self.statements[0]))

    def test_union_join_rowset_matches_or_predicate_on_real_sql_engine(self):
        Base = declarative_base()

        class FakeTH(Base):
            __tablename__ = 'transferhistory_u'
            id = sa.Column(sa.Integer, primary_key=True)
            tmdbid = sa.Column(sa.Integer)
            dest = sa.Column(sa.String)
            dest_fileitem = sa.Column(sa.String)

        eng = sa.create_engine('sqlite:///:memory:')
        Base.metadata.create_all(eng)
        try:
            with Session(eng) as s:
                s.add_all([
                    FakeTH(id=1, tmdbid=10, dest='/mnt/CloudDrive/gd1/电影/A.mkv', dest_fileitem='{"path":"/mnt/CloudDrive/gd1/电影/A.mkv"}'),
                    FakeTH(id=2, tmdbid=20, dest='/mnt/media/电影/A.mkv', dest_fileitem='{"path":"/mnt/media/电影/A.mkv"}'),
                    FakeTH(id=3, tmdbid=30, dest='/mnt/media/电影/B.mkv', dest_fileitem='{"path":"/mnt/media/电影/B.mkv"}'),
                    FakeTH(id=4, tmdbid=40, dest='/mnt/media//bad.mkv', dest_fileitem='{"path":"/mnt/media//bad.mkv"}'),
                    FakeTH(id=5, tmdbid=10, dest='', dest_fileitem=None),
                    FakeTH(id=6, tmdbid=10, dest=None, dest_fileitem=None),
                    FakeTH(id=7, tmdbid=50, dest='', dest_fileitem=None),
                ])
                s.commit()

                dest = FakeTH.dest
                legacy_match = dest.like('/mnt/CloudDrive/gd%/%') | dest.like('/mnt/CloudDrive/GoogleDrive%/%')
                slash_pos = sa.func.instr(sa.func.substr(dest, 17), '/')
                norm_dest = sa.case(
                    (legacy_match & (slash_pos > 0), sa.literal('/mnt/media/') + sa.func.substr(dest, 17 + slash_pos)),
                    else_=dest,
                )
                anomalous = dest.contains('//')
                matches = FakeTH.tmdbid.in_([10])

                # 原始 OR + subquery
                old_sub = s.query(norm_dest).filter(matches, dest != '')
                old_ids = {r.id for r in s.query(FakeTH).filter(matches | norm_dest.in_(old_sub) | anomalous).all()}

                # 新 UNION + JOIN
                destinations = s.query(norm_dest.label('nd')).filter(matches, dest != '').distinct().subquery()
                new_union = sa.union(
                    s.query(FakeTH.id).filter(matches).statement,
                    s.query(FakeTH.id).join(destinations, norm_dest == destinations.c.nd).statement,
                    s.query(FakeTH.id).filter(anomalous).statement,
                )
                new_ids = {r.id for r in s.query(FakeTH).filter(FakeTH.id.in_(new_union)).all()}

                self.assertEqual(old_ids, {1, 2, 4, 5, 6})
                self.assertEqual(new_ids, old_ids)
        finally:
            eng.dispose()
