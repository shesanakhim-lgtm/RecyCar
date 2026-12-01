create extension if not exists pg_trgm;

-- tables

create table if not exists parts (
    part_id          integer primary key,
    handle           text    not null unique,
    title            text    not null,
    sku              text,
    sku_raw          text,
    make_label       text,
    status           text    not null,
    price            numeric(10, 2) check (price >= 0),
    url              text    not null,
    fitment_source   text    check (fitment_source in ('ebay', 'dismantly_title')),
    title_year_from  smallint,
    title_year_to    smallint,
    side             text    check (side in ('left', 'right', 'both')),
    position         text    check (position in ('front', 'rear', 'both')),
    level            text    check (level in ('upper', 'lower', 'both')),
    needs_review     boolean not null default false,
    dismantly_part_id text unique,
    updated_at       timestamptz not null default now(),
    search           tsvector generated always as (to_tsvector('english', title)) stored,
    check (title_year_from <= title_year_to)
);

create table if not exists vehicles (
    vehicle_id  integer primary key,
    make        text not null,
    model       text not null,
    unique (make, model)
);

create table if not exists fitment (
    part_id     integer  not null references parts (part_id) on delete cascade,
    vehicle_id  integer  not null references vehicles (vehicle_id),
    year_from   smallint not null,
    year_to     smallint not null,
    source      text     check (source in ('ebay', 'dismantly_title', 'tag', 'dismantly')),
    primary key (part_id, vehicle_id, year_from, year_to),
    check (year_from <= year_to)
);

create table if not exists part_numbers (
    part_id      integer not null references parts (part_id) on delete cascade,
    part_number  text    not null,
    primary key (part_id, part_number)
);

-- indexes

create index if not exists fitment_vehicle_years_idx on fitment (vehicle_id, year_from, year_to);
create index if not exists part_numbers_number_idx   on part_numbers (part_number);
create index if not exists parts_search_idx          on parts using gin (search);
create index if not exists parts_title_trgm_idx      on parts using gin (title gin_trgm_ops);
create index if not exists parts_status_idx          on parts (status);
create index if not exists vehicles_lower_idx        on vehicles (lower(make), lower(model));

-- views

create or replace view parts_by_vehicle
with (security_invoker = true) as
select v.make, v.model, f.year_from, f.year_to, f.source as fitment_source,
       p.part_id, p.title, p.sku, p.status, p.price, p.side, p.position, p.level, p.url
from fitment f
join vehicles v on v.vehicle_id = f.vehicle_id
join parts    p on p.part_id    = f.part_id;

-- search function

create or replace function search_parts(
    p_make        text     default null,
    p_model       text     default null,
    p_year        integer  default null,
    p_text        text     default null,
    p_side        text     default null,
    p_position    text     default null,
    p_part_number text     default null,
    p_limit       integer  default 10
)
returns table (
    part_id integer, title text, price numeric, url text,
    side text, "position" text, matched_vehicle text, fitment_source text, score real
)
language sql stable
set search_path = public, extensions
as $$
    with q as (
        select case when coalesce(trim(p_text), '') = '' then null
                    else nullif(replace(plainto_tsquery('english', p_text)::text, '&', '|'), '')::tsquery
               end as tsq,
               nullif(upper(regexp_replace(coalesce(p_part_number, ''), '[^A-Za-z0-9]', '', 'g')), '') as pn
    )
    select * from (
        select distinct on (p.part_id)
               p.part_id, p.title, p.price, p.url, p.side, p.position,
               case when v.vehicle_id is null then null
                    else v.make || ' ' || v.model || ' (' || f.year_from || '-' || f.year_to || ')' end
                   as matched_vehicle,
               f.source as fitment_source,
               (case when q.tsq is null then 0 else ts_rank(p.search, q.tsq) end)::real as score
        from parts p
        cross join q
        left join fitment  f on f.part_id = p.part_id
        left join vehicles v on v.vehicle_id = f.vehicle_id
        where p.status = 'Active'
          and not p.needs_review
          and (p_make  is null or lower(v.make)  = lower(p_make))
          and (p_model is null or lower(v.model) = lower(p_model))
          and (p_year  is null or p_year between f.year_from and f.year_to)
          and (q.tsq   is null or p.search @@ q.tsq)
          and (p_side     is null or p.side     is null or p.side     in (lower(p_side), 'both'))
          and (p_position is null or p.position is null or p.position in (lower(p_position), 'both'))
          and (q.pn is null or exists (select 1 from part_numbers n
                                       where n.part_id = p.part_id and n.part_number = q.pn))
        order by p.part_id, score desc
    ) best
    order by best.score desc, best.price
    limit greatest(coalesce(p_limit, 10), 1)
$$;


create sequence if not exists parts_part_id_seq       owned by parts.part_id;
create sequence if not exists vehicles_vehicle_id_seq owned by vehicles.vehicle_id;
alter table parts    alter column part_id    set default nextval('parts_part_id_seq');
alter table vehicles alter column vehicle_id set default nextval('vehicles_vehicle_id_seq');

alter table parts drop constraint if exists parts_status_check;
alter table parts add  constraint parts_status_check
      check (status in ('Active', 'Draft', 'Archived'));

alter table parts add column if not exists has_fitment boolean not null default false;

alter table parts add column if not exists category        text;
alter table parts add column if not exists subcategory     text;
alter table parts add column if not exists part_name       text;
alter table parts add column if not exists part_code       text;
alter table parts add column if not exists chassis         text;
alter table parts add column if not exists donor_stock_ids text;
alter table parts add column if not exists shopify_id      bigint;
alter table parts add column if not exists listed_at       timestamptz;
alter table parts add column if not exists stock_qty       integer;
create index if not exists parts_category_idx on parts (category, subcategory);
update parts p
set has_fitment = x.has
from (select part_id, exists (select 1 from fitment f where f.part_id = parts.part_id) as has
      from parts) x
where x.part_id = p.part_id and p.has_fitment is distinct from x.has;

create index if not exists parts_nofit_make_idx on parts (lower(make_label)) where not has_fitment;
create index if not exists fitment_part_idx     on fitment (part_id);

-- chatbot search: find_parts, vehicle_overview

drop function if exists find_parts(text, text[], integer, text, text, text, text, integer);
create function find_parts(
    p_make        text     default null,
    p_models      text[]   default null,
    p_year        integer  default null,
    p_text        text     default null,
    p_side        text     default null,
    p_position    text     default null,
    p_part_number text     default null,
    p_limit       integer  default 8
)
returns table (
    part_id integer, title text, price double precision, url text,
    side text, "position" text, fits text, fitment_source text, match text, words text
)
language plpgsql stable
set search_path = public, extensions
set jit = off
as $$
#variable_conflict use_column
declare
    v_any    tsquery;
    v_all    tsquery;
    v_pn     text    := nullif(upper(regexp_replace(coalesce(p_part_number, ''), '[^A-Za-z0-9]', '', 'g')), '');
    v_models text[]  := (select array_agg(lower(trim(m))) from unnest(p_models) m where trim(m) <> '');
    v_make   text    := lower(nullif(trim(p_make), ''));
    v_side   text    := lower(nullif(trim(p_side), ''));
    v_pos    text    := lower(nullif(trim(p_position), ''));
    v_limit  integer := greatest(coalesce(p_limit, 8), 1);
begin
    select nullif(string_agg(replace(plainto_tsquery('english', ph)::text, '&', '|'), ' | '), '')::tsquery,
           nullif(string_agg('(' || plainto_tsquery('english', ph)::text || ')', ' | '), '')::tsquery
    into v_any, v_all
    from unnest(string_to_array(coalesce(p_text, ''), ',')) ph
    where plainto_tsquery('english', ph)::text <> '';

    if v_make is not null then
        return query
        with candidates as (
            -- A) parts whose fitment list contains the vehicle
            select f.part_id, 'fitment'::text as match, f.source,
                   v.make || ' ' || v.model || ' (' || f.year_from || '-' || f.year_to || ')' as fits
            from vehicles v
            join fitment f on f.vehicle_id = v.vehicle_id
            where lower(v.make) = v_make
              and (v_models is null or lower(v.model) = any (v_models))
              and (p_year   is null or p_year between f.year_from and f.year_to)
            union all
            select p.part_id, 'title_only', null, null
            from parts p
            where not p.has_fitment
              and lower(p.make_label) = v_make
              and (p_year is null or p_year between p.title_year_from and p.title_year_to)
              and (v_models is null or exists (select 1 from unnest(v_models) m
                                               where p.title ilike '%' || m || '%'))
        ),
        best as (
            select distinct on (p.part_id)
                   p.part_id, p.title, p.price::double precision as price, p.url, p.side, p.position,
                   c.fits, c.source as fitment_source, c.match,
                   (v_all is null or p.search @@ v_all) as all_words,
                   case when v_any is null then 0 else ts_rank(p.search, v_any) end as rank
            from candidates c
            join parts p on p.part_id = c.part_id
            where p.status = 'Active' and coalesce(p.stock_qty, 1) > 0
              and not p.needs_review
              and (v_any  is null or p.search @@ v_any)
              and (v_side is null or p.side     is null or p.side     in (v_side, 'both'))
              and (v_pos  is null or p.position is null or p.position in (v_pos,  'both'))
              and (v_pn   is null or exists (select 1 from part_numbers n
                                             where n.part_id = p.part_id and n.part_number = v_pn))
            order by p.part_id, (c.match = 'fitment') desc, c.fits
        )
        select b.part_id, b.title, b.price, b.url, b.side, b.position, b.fits, b.fitment_source,
               b.match, case when b.all_words then 'all' else 'some' end
        from best b
        order by b.all_words desc, (b.match = 'fitment') desc, b.rank desc, b.price
        limit v_limit;

    elsif v_pn is not null then
        return query
        select p.part_id, p.title, p.price::double precision, p.url, p.side, p.position,
               null::text, null::text, 'no_vehicle'::text,
               case when v_all is null or p.search @@ v_all then 'all' else 'some' end
        from part_numbers n
        join parts p on p.part_id = n.part_id
        where n.part_number = v_pn
          and p.status = 'Active' and coalesce(p.stock_qty, 1) > 0 and not p.needs_review
          and (v_any  is null or p.search @@ v_any)
          and (v_side is null or p.side     is null or p.side     in (v_side, 'both'))
          and (v_pos  is null or p.position is null or p.position in (v_pos,  'both'))
        order by (v_all is null or p.search @@ v_all) desc, p.price
        limit v_limit;

    else
        return query
        select p.part_id, p.title, p.price::double precision, p.url, p.side, p.position,
               null::text, null::text, 'no_vehicle'::text,
               case when v_all is null or p.search @@ v_all then 'all' else 'some' end
        from parts p
        where p.status = 'Active' and coalesce(p.stock_qty, 1) > 0 and not p.needs_review
          and (v_any is null or p.search @@ v_any)
          and (v_side is null or p.side     is null or p.side     in (v_side, 'both'))
          and (v_pos  is null or p.position is null or p.position in (v_pos,  'both'))
        order by (v_all is null or p.search @@ v_all) desc,
                 case when v_any is null then 0 else ts_rank(p.search, v_any) end desc, p.price
        limit v_limit;
    end if;
end
$$;

drop function if exists vehicle_overview(text, text[], integer);
create function vehicle_overview(
    p_make   text,
    p_models text[]  default null,
    p_year   integer default null
)
returns table (category text, parts integer, price_from double precision, price_to double precision)
language plpgsql stable
set search_path = public, extensions
set jit = off
as $$
#variable_conflict use_column
declare
    v_make   text   := lower(nullif(trim(p_make), ''));
    v_models text[] := (select array_agg(lower(trim(m))) from unnest(p_models) m where trim(m) <> '');
begin
    return query
    with ids as (
        select f.part_id
        from vehicles v
        join fitment f on f.vehicle_id = v.vehicle_id
        where lower(v.make) = v_make
          and (v_models is null or lower(v.model) = any (v_models))
          and (p_year   is null or p_year between f.year_from and f.year_to)
        union
        select p.part_id
        from parts p
        where not p.has_fitment
          and lower(p.make_label) = v_make
          and (p_year is null or p_year between p.title_year_from and p.title_year_to)
          and (v_models is null or exists (select 1 from unnest(v_models) m
                                           where p.title ilike '%' || m || '%'))
    ),
    stock as (
        select p.part_id, p.price::double precision as price, p.search
        from ids join parts p on p.part_id = ids.part_id
        where p.status = 'Active' and coalesce(p.stock_qty, 1) > 0 and not p.needs_review
    ),
    cats (ord, category, q) as (values
        ( 0, 'ALL PARTS FOR THIS VEHICLE',            null::tsquery),
        ( 1, 'Headlights',                            to_tsquery('english', 'headlight | headlamp')),
        ( 2, 'Tail lights',                           to_tsquery('english', 'taillight | taillamp | (tail <-> light) | (tail <-> lamp)')),
        ( 3, 'Fog, dome and other lights',            to_tsquery('english', 'fog | dome | (reading <-> lamp) | (marker <-> light)')),
        ( 4, 'Mirrors',                               to_tsquery('english', 'mirror')),
        ( 5, 'Bumpers and grilles',                   to_tsquery('english', 'bumper | (radiator <-> grille) | (kidney <-> grille)')),
        ( 6, 'Hood, fenders, trunk and body panels',  to_tsquery('english', 'hood | bonnet | fender | tailgate | decklid | (trunk <-> lid) | (quarter <-> panel)')),
        ( 7, 'Doors, door panels and handles',        to_tsquery('english', '(door <-> panel) | (door <-> handle) | (door <-> shell) | (door <-> lock) | latch')),
        ( 8, 'Window regulators and switches',        to_tsquery('english', 'regulator | (window <-> switch)')),
        ( 9, 'Glass',                                 to_tsquery('english', 'glass')),
        (10, 'Wheels and tires',                      to_tsquery('english', 'rim | tire | (wheel <-> cap) | (spare <-> wheel)')),
        (11, 'Suspension and steering',               to_tsquery('english', '(control <-> arm) | strut | shock | knuckle | spindle | (coil <-> spring) | (air <-> spring) | (steering <-> rack) | (rack <-> pinion) | (sway <-> bar) | stabilizer')),
        (12, 'Brakes',                                to_tsquery('english', 'caliper | rotor | (brake <-> booster) | (master <-> cylinder) | (abs <-> pump) | (anti <-> lock)')),
        (13, 'Engine, cooling and intake',            to_tsquery('english', 'alternator | starter | radiator | manifold | turbo | turbocharger | throttle | (engine <-> mount) | (water <-> pump) | (air <-> intake) | (oil <-> cooler) | intercooler')),
        (14, 'Transmission and drivetrain',           to_tsquery('english', 'transmission | differential | driveshaft | (drive <-> shaft) | (axle <-> shaft) | (transfer <-> case)')),
        (15, 'Exhaust',                               to_tsquery('english', 'exhaust | muffler | catalytic')),
        (16, 'Seats and seat belts',                  to_tsquery('english', 'seat | headrest | seatbelt')),
        (17, 'Interior trim, console and dashboard',  to_tsquery('english', 'console | dashboard | dash | glove | armrest | (trim <-> panel) | carpet | (sun <-> visor)')),
        (18, 'Steering wheel, column and airbag',     to_tsquery('english', '(steering <-> wheel) | (steering <-> column) | airbag | (clock <-> spring)')),
        (19, 'Audio, navigation and displays',        to_tsquery('english', 'radio | speaker | amplifier | subwoofer | navigation | display | screen | (head <-> unit) | antenna')),
        (20, 'Instrument cluster and switches',       to_tsquery('english', 'cluster | speedometer | switch')),
        (21, 'Control modules and computers',         to_tsquery('english', 'module | computer | ecu')),
        (22, 'Climate control and A/C',               to_tsquery('english', 'heater | blower | climate | (air <-> conditioning) | (ac <-> compressor) | condenser | evaporator')),
        (23, 'Wipers and washers',                    to_tsquery('english', 'wiper | washer')),
        (24, 'Fuel system',                           to_tsquery('english', 'fuel | injector'))
    )
    select c.category, count(s.part_id)::integer, min(s.price), max(s.price)
    from cats c
    left join stock s on c.q is null or s.search @@ c.q
    group by c.ord, c.category
    having count(s.part_id) > 0 or c.ord = 0
    order by c.ord;
end
$$;

create or replace view catalog_models
with (security_invoker = true) as
select make, string_agg(model, ', ' order by model) as models, count(*) as model_count
from vehicles group by make;

-- security

alter table parts        enable row level security;
alter table vehicles     enable row level security;
alter table fitment      enable row level security;
alter table part_numbers enable row level security;


create table if not exists sales (
    line_item_id       bigint primary key,
    order_id           bigint not null,
    order_name         text,
    sold_at            timestamptz not null,
    updated_at         timestamptz,
    cancelled_at       timestamptz,
    financial_status   text,
    fulfillment_status text,
    part_id            integer references parts (part_id) on delete set null,
    handle             text,
    shopify_product_id bigint,
    title              text,
    sku                text,
    quantity           integer not null,
    returned_quantity  integer not null default 0,
    unit_price         numeric(10, 2),
    currency           text,
    channel            text not null default 'shopify'
);
create index if not exists sales_part_idx on sales (part_id);
create index if not exists sales_sold_at_idx on sales (sold_at);

create table if not exists sync_log (
    sync_id      bigint generated always as identity primary key,
    source       text not null default 'shopify',
    mode         text not null,
    started_at   timestamptz not null,
    finished_at  timestamptz not null default now(),
    parts_seen   integer,
    sales_seen   integer,
    note         text
);

alter table sales    enable row level security;
alter table sync_log enable row level security;

do $$
begin
    if exists (select 1 from pg_roles where rolname = 'powerbi_reader') then
        grant select on sales, sync_log to powerbi_reader;
        drop policy if exists powerbi_read on sales;
        drop policy if exists powerbi_read on sync_log;
        create policy powerbi_read on sales    for select to powerbi_reader using (true);
        create policy powerbi_read on sync_log for select to powerbi_reader using (true);
    end if;
end $$;
