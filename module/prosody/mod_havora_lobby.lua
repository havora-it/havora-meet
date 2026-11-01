-- Von havora verwaltet (Modul meet, meet.lobby: always).
-- Dauerhafte Lobby für jeden Raum (auf der Haupt-MUC-Komponente):
--  * Wer mit JWT kommt (angemeldet über meet-api), wird owner (Moderation)
--    und betritt den Raum direkt.
--  * Der erste Teilnehmer ohne JWT (Gast, Jigasi) schaltet die Lobby ein,
--    auch wenn der Raum noch leer ist (mod_persistent_lobby hält sie offen).
--    Gäste warten dort, bis die Moderation sie hereinlässt.
--  * Schaltet die Moderation die Lobby aus, bleibt sie für diesen Raum aus.
-- Läuft vor der Prüfung von mod_muc_lobby_rooms (Priorität -4).
local util = module:require "util";
local is_admin = util.is_admin;
local is_healthcheck_room = util.is_healthcheck_room;

module:hook("muc-occupant-pre-join", function (event)
    local room, occupant, session = event.room, event.occupant, event.origin;
    if is_admin(occupant.bare_jid) or is_healthcheck_room(room.jid) then
        return;
    end
    if session and session.auth_token then
        room:set_affiliation(true, occupant.bare_jid, "owner");
        -- Rolle neu setzen: beim Anlegen des Teilnehmers galt noch die alte
        -- Zugehörigkeit (in einem Raum mit Lobby: keine Rolle)
        occupant.role = room:get_default_role("owner") or "moderator";
        return;
    end
    if not room._data.havora_lobby_started and not room:get_members_only() then
        room._data.havora_lobby_started = true;
        module:log("info", "Lobby für %s eingeschaltet (Gast vor der Moderation)", room.jid);
        prosody.events.fire_event("create-persistent-lobby-room", {
            room = room;
            reason = "waiting-for-host";
            skip_display_name_check = true;
        });
    end
end, 5);
