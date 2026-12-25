"""What a person asks of the tables of a company, as an agent writes it (``cogno_mcp.door.db_tools``).

Every statement here is let through, and PostgreSQL reads what is sent for it: ``test_door_db_tools.py`` holds
the first, and ``tests/integration/test_door_db_tools_postgres.py`` sends each one to a server for the second.
The tables are ``orders`` (``id``, ``note``, ``total``, ``placed``) and ``parts`` (``id``).
"""

from __future__ import annotations

STATEMENTS = tuple(line.strip() for line in """
    select * from orders
    select id, note from orders where id = 1
    select o.* from orders o
    select o.*, p.id as part from orders o join parts p on p.id = o.id
    select *, id + 1 as next from orders
    select all id from orders
    select count(*) from orders
    select count(*) as orders, count(distinct note) as notes, sum(total) as total from orders
    select min(placed), max(placed), max(placed) - min(placed) as days from orders
    select round(avg(total), 2) as mean, stddev(total), variance(total) from orders
    select bool_and(total > 1), bool_or(note = 'QUARTZ') from orders
    select note, count(*) n from orders group by note having count(*) > 0 order by n desc, note asc limit 10
    select note, sum(total) from orders group by 1 order by 2 desc
    select sum(total) filter (where total > 1), count(*) filter (where note like 'Q%') from orders
    select sum(case when note like 'Q%' then total else 0 end) from orders
    select to_char(placed, 'YYYY-MM') as month, sum(total) from orders group by month order by month
    select date_trunc('month', placed)::date as month, count(*) from orders group by 1 order by 1 desc limit 12
    select date_part('year', placed) y, date_part('dow', placed) d, count(*) from orders group by 1, 2 order by 1, 2
    select to_char(placed, 'DD/MM/YYYY'), to_char(total, 'FM999,999,990.00') from orders
    select id from orders where placed between date '2031-01-01' and date '2031-01-31'
    select id from orders where placed >= '2031-01-01' and placed < '2031-02-01'
    select id from orders where placed >= current_date - interval '30 days'
    select id from orders where placed >= date_trunc('month', current_date) or placed is null
    select id, current_date - placed as age, placed + 7 as due, placed + time '10:00' from orders
    select count(*) from orders where placed + interval '1 month' > now() - interval '2 hours'
    select id from orders where placed = (select max(placed) from orders)
    select now()::date, current_timestamp - interval '1 day' from orders
    select id from orders where note like 'QU%'
    select id from orders where note ilike '%quartz%' and note not like '%50%%'
    select id from orders where lower(note) like lower('%QUA%')
    select id from orders where note = 'it''s' or btrim(lower(note)) = 'quartz'
    select upper(substr(note, 1, 1)), length(note) from orders where length(note) > 3
    select coalesce(total, 0), nullif(total, 0), greatest(total, 1), least(total, id) from orders
    select id, case when total < 10 then 'low' when total between 10 and 99 then 'middle' else 'high' end band from orders
    select case note when 'QUARTZ' then 1 else 2 end from orders
    select abs(-total), ceil(total), floor(total), trunc(total, 1), -id, 2 * (id + 1), id / 2.0, id % 2 from orders
    select id::text, cast(id as text), cast(total as numeric(9, 2)), total::int, '10'::int from orders
    select '2031-01-02'::date, timestamp '2031-01-02 10:00', timestamptz '2031-01-02 10:00+00' from orders
    select id from orders where id in (1, 2, 3) and note not in ('a', 'b')
    select id from orders where (id, note) in ((1, 'QUARTZ'), (2, 'OPAL'))
    select id from orders where not (id = 2 or id = 3) and total is not null
    select id from orders where total is distinct from 5 and (total > 1) is true
    select id from orders where id in (select id from parts)
    select id from parts where id not in (select id from orders) order by id limit 5 offset 2
    select id from orders o where exists (select 1 from parts p where p.id = o.id)
    select id from parts p where not exists (select 1 from orders o where o.id = p.id) limit 3
    select id from orders where id = any (select id from parts) and id <= all (select id from parts)
    select id, (select count(*) from parts p where p.id > o.id) n from orders o
    select o.id, p.id from orders o inner join parts p on p.id = o.id
    select o.id, p.id from orders o left join parts p on p.id = o.id and p.id > 5
    select o.id, p.id from orders o left outer join parts p using (id) where p.id is null
    select o.id, p.id from orders o right join parts p on p.id = o.id limit 5
    select id, o.note from orders o full join parts p using (id) order by id limit 5
    select count(*) from orders o cross join parts p
    select count(*) from orders o, parts p where p.id = o.id
    select a.id from orders a join orders b on b.id = a.id join parts p on p.id = a.id and p.id < 9
    select a.id from orders a join (parts b join parts c on c.id = b.id) on b.id = a.id
    select x.id from (orders x left join parts y on y.id = x.id)
    select o.id, x.n from orders o left join (select id, count(*) n from parts group by id) x on x.id = o.id
    select n, count(*) from (select id % 3 as n from parts) as x group by n order by n
    select distinct note from orders order by note
    select distinct on (note) note, id, placed from orders order by note, placed desc
    select id from orders union select id from parts order by id limit 5
    select id from orders union all select id from parts where id = 5
    (select id from orders order by id limit 1) union all (select id from parts order by id desc limit 1)
    select id from parts except select id from orders order by id limit 3
    select id from parts intersect select id from orders
    with x as (select id, total * 2 t from orders) select x.id, t from x where t > 1
    with m as (select date_trunc('month', placed) m, sum(total) t from orders group by 1) select m, t, t - lag(t) over (order by m) from m order by m
    with a as (select id from orders), b as (select id from parts where id < 5) select a.id, b.id from a join b on b.id >= a.id
    select id, row_number() over (order by id), rank() over (order by total desc), dense_rank() over (order by total) from orders
    select id, sum(total) over (partition by note order by placed), count(*) over () from orders
    select id, lag(total) over (order by placed), lead(total, 1) over (order by placed) from orders
    select id, first_value(note) over (partition by placed order by id), last_value(note) over (order by id) from orders
    select * from (select id, row_number() over (partition by note order by placed desc) r from orders) x where r = 1
    select id from orders order by total desc, id
    select id from orders order by lower(note), 1 offset 0
    select id from orders order by total nulls last
    select id from orders order by total desc nulls last, placed asc nulls first limit 3
    select id, rank() over (partition by note order by total desc nulls last) from orders
    select sum(total order by placed nulls first) from orders
    select id from orders order by case when id > 1 then total end nulls last
    select total * .5, round(total * .15, 2), -.5, .25 + 1 from orders where total > .5 and total not in (.1, .2)
    select now() at time zone 'UTC', (now() at time zone 'America/Sao_Paulo')::date from orders
    select id from orders where (placed::timestamp at time zone 'UTC') at time zone 'Europe/Lisbon' < now() at time zone 'UTC' + interval '1 day' or true
    select date_trunc('day', placed at time zone 'UTC') as day, count(*) from orders group by date_trunc('day', placed at time zone 'UTC')
    select count(*) from (select distinct note from orders)
    select * from (select id from orders) limit 1
    select count(*) from ((select id from orders) union (select id from parts))
    select count(*) from (select id from orders), (select id from parts) where true
    select o.id from orders o join (select id from parts) on true left join (select 1 one) as z on true limit 3
    select count(*) from (select * from (select id from orders) where id > 0)
""".strip().splitlines())
