# Fixer's private Discord server: who is who there, as the bridge's roster table (snake_case).
# Used by Fixer (machines/tsugumi/agent-dadboard.nix) and by Saya, a guest there
# (machines/saya/agents.nix).
let main = import ./agent-roster.nix; in {
  channelId = "1586385249854558208";
  roster = {
    guild_id = "1586385158880239699";
    admin_role_id = "1586397939620782131";
    # The family: everyone with this role may ask Fixer (Baughn, msg 1586496274318893070).
    more_admin_role_ids = [ "1586496113857269760" ];
    humans = {
      baughn = { discord_id = main.humans.baughn.discordId; role = "owner"; };
      # Add sister once she creates a Discord account:
      # sister = { discord_id = "..."; role = "admin"; };
    };
    agents = {
      dadboard = {
        discord_id = "1586387636539494533";
        display_name = "Fixer";
        description = "Private Dadboard family agent (Gemini Neon) for email triage, board curation, diagnostics, and approved fixes.";
      };
      saya = {
        discord_id = main.agents.saya.discordId;
        display_name = main.agents.saya.displayName;
        description = "Runs on Svein's desktop; changes the NixOS configuration (machine-config), which Svein approves. Also a member of another Discord server.";
      };
    };
  };
}
