import { setDefaultResultOrder } from "node:dns";
import { setDefaultAutoSelectFamilyAttemptTimeout } from "node:net";
import app from "./app";
import { logger } from "./lib/logger";

// Node gives each address 250 ms to connect, too short for a first connection from Render
// to India. IPv4 goes first so the longer wait is not spent on an unreachable IPv6 address.
setDefaultResultOrder("ipv4first");
setDefaultAutoSelectFamilyAttemptTimeout(2500);

const rawPort = process.env["PORT"];

if (!rawPort) {
  throw new Error(
    "PORT environment variable is required but was not provided.",
  );
}

const port = Number(rawPort);

if (Number.isNaN(port) || port <= 0) {
  throw new Error(`Invalid PORT value: "${rawPort}"`);
}

app.listen(port, (err) => {
  if (err) {
    logger.error({ err }, "Error listening on port");
    process.exit(1);
  }

  logger.info({ port }, "Server listening");
});
