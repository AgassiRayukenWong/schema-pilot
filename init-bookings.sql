BEGIN;

CREATE TABLE public.guests (
    id integer PRIMARY KEY,
    full_name text NOT NULL
);

CREATE TABLE public.rooms (
    id integer PRIMARY KEY,
    name text NOT NULL UNIQUE
);

CREATE TABLE public.bookings (
    id integer PRIMARY KEY,
    guest_id integer NOT NULL REFERENCES public.guests(id),
    room_id integer NOT NULL REFERENCES public.rooms(id),
    check_in date NOT NULL
);

INSERT INTO public.guests (id, full_name) VALUES
    (1, 'Camille Martin'),
    (2, 'Noah Bernard'),
    (3, 'Ines Petit');

INSERT INTO public.rooms (id, name) VALUES
    (1, 'Lotus'),
    (2, 'Orchid'),
    (3, 'Jade');

INSERT INTO public.bookings (id, guest_id, room_id, check_in) VALUES
    (1, 1, 1, '2026-10-04'),
    (2, 2, 1, '2026-10-08'),
    (3, 3, 1, '2026-10-12'),
    (4, 1, 2, '2026-10-20');

GRANT USAGE ON SCHEMA public TO schema_pilot_reader;
GRANT SELECT ON public.guests, public.rooms, public.bookings TO schema_pilot_reader;

COMMIT;