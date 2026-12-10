// Tells GateKeeper the browser's time zone (read by the server from the user_timezone cookie).
document.cookie = "user_timezone=" + Intl.DateTimeFormat().resolvedOptions().timeZone + "; path=/; SameSite=Lax";
