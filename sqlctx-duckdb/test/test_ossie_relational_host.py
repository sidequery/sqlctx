"""DuckDB namespace precedence and relational SQL beyond the upstream examples."""

from pathlib import Path

from test_catalog_host import execute, literal

SCOTT = Path(__file__).resolve().parents[2] / "tests/ossie-fixtures/upstream/ba526df/compliance/query/scott"
SETUP = (
    (SCOTT / "scott.sql").read_text()
    + f"""
select * from sqlctx_load_file({literal(str(SCOTT / "scott_model.ossie.yaml"))});
"""
)


def test_ossie_dataset_qualification_and_physical_shadowing():
    results = execute(
        """
        create temp table emp as select 42 as emp_count;
        select emp_count from emp;
        with emp as (select 99 as emp_count)
        select agg(scott_model.emp.emp_count) as n from scott_model.emp;
        with scott_model as (select 7 as n) select n from scott_model;
        create schema scott_model;
        create table scott_model.emp as select 17 as emp_count;
        select emp_count from scott_model.emp;
        drop table scott_model.emp;
        select agg(emp_count) as n from scott_model.emp;
        """,
        setup=SETUP,
    )
    assert [int(next(iter(rows[0].values()))) for rows in results] == [42, 14, 7, 17, 14]


def test_ossie_joins_preserve_aliases_and_use_iso_weekdays_only_in_model_sql():
    results = execute(
        """
        select date_part('dayofweek', hiredate) as d from scott.emp where ename = 'WARD';
        select date_part('dayofweek', e.hiredate) as d,
               agg(e.emp_count) as employees, agg(d.dept_count) as departments
        from (scott_model.emp e join scott_model.dept d using (deptno))
        left join scott_model.emp m on e.mgr = m.empno
        where e.ename = 'WARD'
        group by all;
        """,
        setup=SETUP,
    )
    assert results[0] == [{"d": 0}]
    assert results[1] == [{"d": 7, "employees": 1, "departments": 1}]
