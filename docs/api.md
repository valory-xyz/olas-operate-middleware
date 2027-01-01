# Olas-Operate API reference

## Launch config

`operate daemon` reads one UTF-8 JSON line from stdin before it binds its port, then stops reading stdin:

```json
{"token": "<new random value each launch>", "allowed_origin": "http://localhost:<port>"}
```

It exits with an error, without serving, if stdin cannot be read, closes or sends a blank line, or the line does not arrive within 10 seconds; if the line is not valid JSON or not a JSON object; if `token` is missing, not a string or empty; or if `allowed_origin` is anything other than `http://localhost:<port>`. The token is kept in memory only.

Once the line is read, stdin is closed and fd 0 points at the null device; on Windows that also becomes the process's standard input handle, and a failure to set it is logged without stopping the daemon. Every `subprocess` the daemon starts gets its own stdin: the null device, or a pipe that carries a non-AEA agent's key secret and is then closed. `multiprocessing` children inherit the detached stdin.

## Start failures

When `operate daemon` cannot start for one of these reasons, the last line it writes to stderr is `PEARL_START_FAILURE` and a JSON object, and its exit code is not 0:

```
PEARL_START_FAILURE {"code": "FILE_UNREADABLE", "file": "wallets/ethereum.json"}
```

| `code` | `file` | When |
|---|---|---|
| `DISK_FULL` | — | a write the start needs fails because the disk is full |
| `FILE_UNREADABLE` | relative to the operate home, with `/` | `user.json`, `wallets/ethereum.json` or `pearl_store.json` is damaged and no allowed backup works, a finished wallet's file is missing, a backup that one of these or `settings.json` needs cannot be put in place or may not be read, one of them may not be read, or a damaged `settings.json` cannot be removed |
| `NEWER_VERSION` | — | `settings.json` or `pearl_store.json` was written by a newer version |

Any other failure writes no such line. How files are checked and restored: `docs/architecture-overview.md#files-at-start`.

## Request rules

Each request passes these, in order, before its route runs:

| Rule | Request | Response |
|---|---|---|
| CORS | From `allowed_origin` | CORS headers. Preflights are answered without the token and may ask for the `Authorization` and `Content-Type` headers |
| CORS | From any other origin | No CORS headers |
| CORS | Preflight from any other origin | `400 Disallowed CORS origin` (plain text), with no token check |
| Token | No `Authorization: Bearer <token>`, or another value | `401 {"error": "Unauthorized."}` |
| Token | A websocket without `Authorization: Bearer <token>`, or with another value | Closed with code `1008` before any route runs |
| JSON | `POST`, `PUT`, `PATCH` or `DELETE` without `Content-Type: application/json` (any `charset`) | `415 {"error": "Content-Type must be application/json."}` |
| JSON | A JSON write with an empty body | The route reads `{}` |

Apart from CORS preflights, the only request served without the token is a `GET` of the kill route, whose path is the secret in `operate.kill` in the operate home. `GET /shutdown` needs the token.

## Authentication

Every request needs the launch token (see [Request rules](#request-rules)). On top of that, routes that need an account or a logged-in user check for them through `declares()`: users must first create an account and log in to use those routes.

Each write route declares its preconditions with `declares()` (`operate/operate_http/route_checks.py`), and the declaration is what runs them: `account_required`, `login_required`, `logout_required`, `password_in_body`, or `public` with a reason. A test fails on any write route, `/shutdown` or the kill route without a declaration.

`password_in_body` (`/api/wallet/withdraw`, `/api/wallet/private_key`, `/api/wallet/mnemonic`) accepts only the account's current password. A request without a string `password` gets the same `401` as a wrong one.

### Password attempt limit

Every route that checks the account password goes through one limiter: `POST /api/account/login`, the `password_in_body` routes, `PUT /api/wallet/safe` and `PUT /api/account` with `old_password`. Wrong passwords are counted across all of them; the middleware's own re-checks are not counted.

- 5 wrong passwords in a row start a 5 second wait; each further wrong password starts it again
- 20 wrong passwords lock every password check until the middleware restarts, `PUT /api/account` with `mnemonic` succeeds, or `POST /api/wallet/recovery/complete` succeeds
- A correct password clears the count
- A try during the wait, or while locked, is refused without checking the password and is not counted
- `POST /api/wallet/recovery/complete` waits for any password check or change under way before it sets the new password, and clears the count, the wait and the lock once it succeeds

The count is held in memory only. A refused try, and the wrong password that starts a wait or the lock, answer:

**Response (Too many attempts - 429):**

```json
{
  "error": "too_many_attempts",
  "state": "slowed",
  "retry_after": 5
}
```

`state` is `slowed` or `locked`. `retry_after` is the whole seconds until the next try is checked, and `null` when locked. A `slowed` answer also carries the header `Retry-After: <retry_after>`.

## Error Handling

All endpoints return error responses in JSON format, except the plain-text `400 Disallowed CORS origin` answer to a preflight from another origin:

```json
{
  "error": "Error message description"
}
```

The API uses appropriate HTTP status codes:

- `400 Bad Request`: Invalid request parameters
- `401 Unauthorized`: Missing or wrong launch token, not logged in, or invalid credentials
- `403 Forbidden`: Logged in where a route requires being logged out
- `404 Not Found`: Resource not found
- `409 Conflict`: Request conflicts with the current state of the resource
- `415 Unsupported Media Type`: A write without `Content-Type: application/json`
- `429 Too Many Requests`: A password try refused by the [password attempt limit](#password-attempt-limit)
- `500 Internal Server Error`: Server-side errors. An error no route handles returns `{"error": "Internal server error. Please check the logs."}`; the detail is only logged

## General API Information

### `GET /api`

Get basic API information.

**Response (Success - 200):**

```json
{
  "name": "Operate HTTP server",
  "version": "0.1.0.rc0",
  "home": "/path/to/operate/home"
}
```

### `GET /api/settings`

Get current settings.

**Response (Success - 200):**

```json
{
  "version": 1,
  "eoa_topups": {
    "gnosis": {
      "0x0000000000000000000000000000000000000000": "750000000000000000"
    }
  },
  "eoa_thresholds": {
    "gnosis": {
      "0x0000000000000000000000000000000000000000": 500000000000000000
    }
  }
}
```

## Account Management

### `GET /api/account`

Get account setup status.

**Response (Success - 200):**

```json
{
  "is_setup": true,
  "status": "ready"
}
```

| `status` | Meaning |
|---|---|
| `ready` | `user.json` is there |
| `missing` | `user.json` is not there, but a file in `wallets/`, `keys/`, `services/` or `wallet_recovery/*/old/` is |
| `none` | there is no account data; the system's own files, such as `.DS_Store`, do not count |

`is_setup` is `true` only for `ready`.

### `POST /api/account`

Create a new user account.

**Request Body:**

```json
{
  "password": "your_password"
}
```

**Response (Success - 200):**

```json
{
  "error": null
}
```

**Response (Password too short - 400):**

```json
{
  "error": "Password must be at least 8 characters long."
}
```

**Response (Account exists - 409):**

```json
{
  "error": "Account already exists."
}
```

**Response (Account file missing, other account data exists - 409):**

```json
{
  "error": "The account file is missing, but other account data exists."
}
```

### `PUT /api/account`

Update account password.

**Request Body (with current password):**

```json
{
  "old_password": "your_old_password",
  "new_password": "your_new_password"
}
```

**Request Body (with mnemonic):**

```json
{
  "mnemonic": ["word1", "word2", "word3", ...],
  "new_password": "your_new_password"
}
```

**Response (Success - 200):**

```json
{
  "error": null,
  "message": "Password updated successfully."
}
```

**Response (Success with mnemonic - 200):**

```json
{
  "error": null,
  "message": "Password updated successfully using seed phrase."
}
```

**Response (Missing parameters - 400):**

```json
{
  "error": "Exactly one of 'old_password' or 'mnemonic' (seed phrase) is required."
}
```

**Response (Both parameters provided - 400):**

```json
{
  "error": "Exactly one of 'old_password' or 'mnemonic' (seed phrase) is required."
}
```

**Response (New password too short - 400):**

```json
{
  "error": "New password must be at least 8 characters long."
}
```

**Response (Invalid old password - 400):**

```json
{
  "error": "Failed to update password: Password is not valid."
}
```

**Response (Invalid mnemonic - 400):**

```json
{
  "error": "Failed to update password: Seed phrase is not valid."
}
```

**Response (Too many attempts - 429):** with `old_password` only; see [Password attempt limit](#password-attempt-limit). A successful update with `mnemonic` clears the limit.

**Response (No account - 404):**

```json
{
  "error": "User account not found."
}
```

**Response (Update failed - 500):**

```json
{
  "error": "Failed to update password. Please check the logs."
}
```

### `POST /api/account/login`

Validate user credentials and establish a session.

A successful login also starts two background jobs: the recurring funding job, and a one-shot service maintenance task. Maintenance failures never affect the login response; they are logged and retried at the next login.

A successful login re-encrypts a seed phrase file stored at an older hashing cost. The new file must decrypt to the same phrase before it replaces the old one; a failure keeps the old file, is logged, and does not affect the login response.

**Request Body:**

```json
{
  "password": "your_password"
}
```

**Response (Success - 200):**

```json
{
  "message": "Login successful."
}
```

**Response (Invalid password - 401):**

```json
{
  "error": "Password is not valid."
}
```

**Response (No account - 404):**

```json
{
  "error": "User account not found."
}
```

**Response (Too many attempts - 429):** see [Password attempt limit](#password-attempt-limit).

### `GET /api/account/password_limiter`

Whether password checks are open, slowed or locked. Needs an account, not a login.

**Response (Success - 200):**

```json
{
  "state": "slowed",
  "retry_after": 3
}
```

`state` is `open`, `slowed` (a wait is running) or `locked`. `retry_after` is the whole seconds left in the wait, and `null` when `open` or `locked`.

**Response (No account - 404):**

```json
{
  "error": "User account not found."
}
```

## Wallet Management

### `GET /api/wallet`

Get all wallets.

**Response (Success - 200):**

```json
[
  {
    "address": "0x...",
    "ledger_type": "ethereum",
    "safe_chains": ["gnosis"],
    "safes": {
      "gnosis": "0x..."
    }
  }
]
```

### `POST /api/wallet`

Create a new wallet.

Files that an earlier creation left when it stopped halfway are moved to `wallets/incomplete_*` first, so the request can simply be sent again. If the wallet is not complete but there are signs that it was finished (its config without its key, or those in [Files at start](architecture-overview.md#files-at-start)), they stay where they are and the creation fails.

**Request Body:**

```json
{
  "ledger_type": "ethereum"
}
```

**Response (Success - 200):**

```json
{
  "wallet": {
    "address": "0x...",
    "ledger_type": "ethereum",
    "safe_chains": []
  },
  "mnemonic": ["word1", "word2", "word3", ...]
}
```

**Response (Wallet exists - 200):**

```json
{
  "wallet": {
    "address": "0x...",
    "ledger_type": "ethereum",
    "safe_chains": ["gnosis"],
    "safes": {
      "gnosis": "0x..."
    }
  },
  "mnemonic": null
}
```

**Response (No account - 404):**

```json
{
  "error": "User account not found."
}
```

**Response (Not logged in - 401):**

```json
{
  "error": "User not logged in."
}
```

### `POST /api/wallet/withdraw`

Withdraw funds to the target account, using Master Safe first and
falling back to Master EOA if needed. All Master Safe transfers of a
chain are batched into a single MultiSend transaction; only the Master
EOA legs (if any) settle as additional individual transactions. The
per-asset `transfer_txs` lists are preserved for compatibility — assets
withdrawn in the same batch share the same transaction hashes.

**Request Body:**

```json
{
  "password": "your_password",
  "to": "0x...",
  "withdraw_assets": {
    "gnosis": {
      "0x0000000000000000000000000000000000000000": "1000000000000000000",
      "0x...": "500000000000000000"
    }
  }
}
```

**Response (Success - 200):**

```json
{
  "message": "Funds withdrawn successfully.",
  "transfer_txs": {
    "gnosis": {
      "0x0000000000000000000000000000000000000000": ["0x...", "0x..."],  // Txs of the chain's batched withdrawal (shared across its assets): one batched Master Safe tx and/or Master EOA txs
      "0x...": ["0x...", "0x..."]
    }
  }
}
```

**Response (Not logged in - 401):**

```json
{
  "error": "User not logged in."
}
```

**Response (Missing or invalid password - 401):**

```json
{
  "error": "Password is not valid."
}
```

**Response (Too many attempts - 429):** see [Password attempt limit](#password-attempt-limit).

**Response (Insufficient funds - 400):**

```json
{
  "error": "Failed to withdraw funds. Insufficient funds: (...)",
  "transfer_txs": {
    "gnosis": {
      "0x0000000000000000000000000000000000000000": ["0x...", "0x..."],  // Txs of the chain's batched withdrawal (shared across its assets): one batched Master Safe tx and/or Master EOA txs
      "0x...": ["0x...", "0x..."]
    }
  }  
}
```

**Response (Failed - 500):**

```json
{
  "error": "Failed to withdraw funds. Please check the logs.",
  "transfer_txs": {
    "gnosis": {
      "0x0000000000000000000000000000000000000000": ["0x...", "0x..."],  // Txs of the chain's batched withdrawal (shared across its assets): one batched Master Safe tx and/or Master EOA txs
      "0x...": ["0x...", "0x..."]
    }
  }  
}
```

### `POST /api/wallet/private_key`

Get Master EOA private key.

**Request Body:**

```json
{
  "password": "your_password",
  "ledger_type": "ethereum"
}
```

**Response (Success - 200):**

```json
{
  "private_key": "0x..."
}
```

**Response (No account - 404):**

```json
{
  "error": "User account not found."
}
```

**Response (Not logged in - 401):**

```json
{
  "error": "User not logged in."
}
```

**Response (Missing or invalid password - 401):**

```json
{
  "error": "Password is not valid."
}
```

**Response (Too many attempts - 429):** see [Password attempt limit](#password-attempt-limit).

### `POST /api/wallet/mnemonic`

Get Master EOA mnemonic.

**Request Body:**

```json
{
  "password": "your_password",
  "ledger_type": "ethereum"
}
```

**Response (Success - 200):**

```json
{
  "mnemonic": ["word1", "word2", "word3", ...]
}
```

**Response (Mnemonic file does not exist - 404):**

```json
{
  "error": "Mnemonic file does not exist."
}
```

**Response (No account - 404):**

```json
{
  "error": "User account not found."
}
```

**Response (Not logged in - 401):**

```json
{
  "error": "User not logged in."
}
```

**Response (Missing or invalid password - 401):**

```json
{
  "error": "Password is not valid."
}
```

**Response (Too many attempts - 429):** see [Password attempt limit](#password-attempt-limit).

**Response (Failed - 500):**

```json
{
  "error": "Failed to retrieve mnemonic. Please check the logs."
}
```

### `GET /api/wallet/extended`

Get extended wallet information including safes and additional metadata.

**Response (Success - 200):**

```json
[
  {
    "address": "0x...",
    "ledger_type": "ethereum",
    "safe_chains": ["gnosis"],
    "safes": {
      "gnosis": {
        "0x...": {
          "backup_owners": ["0x..."],
          "balances": {
            "0x0000000000000000000000000000000000000000": "1000000000000000000",
            "0x...": "500000000000000000"
          }
        }
      }
    },
    "balances": {
      "gnosis": {
        "0x...": {
            "0x0000000000000000000000000000000000000000": "1000000000000000000",
            "0x...": "500000000000000000"
        },
        "0x...": {
            "0x0000000000000000000000000000000000000000": "1000000000000000000",
            "0x...": "500000000000000000"
        },        
      }
    },
    "extended_json": true,
    "all_safes_have_backup_owner": true,
    "consistent_safe_address": true,
    "consistent_backup_owner": true,
    "consistent_backup_owner_count": true
  }
]
```

**Response (No safes - 200):**

```json
[
  {
    "address": "0x...",
    "ledger_type": "ethereum",
    "safe_chains": []
  }
]
```

### `GET /api/wallet/safe`

Get all safes for all wallets.

**Response (Success - 200):**

```json
[
  {
    "ethereum": ["0x..."]
  }
]
```

## Wallet Recovery

### `POST /api/wallet/recovery/prepare`

Prepare wallet recovery. Creates a new recovery bundle or returns the last incomplete bundle if it contains partial backup owner swaps.

**Request Body:**

```json
{
  "new_password": "your_new_password"
}
```

**Response (Success - 200):**

```json
{
  "id": "bundle_123",
  "wallets": [
    {
      "current_wallet": {
        "address": "0x...",
        "safes": {
          "gnosis": {
            "0x...": {
              "owners": ["0x...", "0x..."],
              "backup_owners": ["0x...", "0x..."],
              "owner_to_remove": "0x...",
              "owner_to_add": "0x..."
            }
          },
          "base": {
            "0x...": {
              "owners": ["0x...", "0x..."],
              "backup_owners": ["0x...", "0x..."],
              "owner_to_remove": "0x...",
              "owner_to_add": "0x..."
            }
          }
        },
        "safe_chains": [
          "gnosis",
          "base"
        ],
        "ledger_type": "ethereum",
        "safe_nonce": 1234567890
      },
      "new_wallet": {
        "address": "0x...",
        "safes": {},
        "safe_chains": [],
        "ledger_type": "ethereum",
        "safe_nonce": 1234567890
      },
      "new_mnemonic": ["word1", "word2", "word3", ...]
    },
  ],
  "status": "PREPARED",
  "all_safes_have_backup_owner": true,
  "consistent_safe_address": true,
  "consistent_backup_owner": true,
  "consistent_backup_owner_count": true,
  "prepared": true,
  "has_swaps": false,
  "has_pending_swaps": true,
  "num_safes": 2,
  "num_safes_with_new_wallet": 0,
  "num_safes_with_old_wallet": 2,
  "num_safes_with_both_wallets": 0
}
```

**Response (No account - 404):**

```json
{
  "error": "User account not found."
}
```

**Response (Logged in - 403):**

```json
{
  "error": "User must be logged out to perform this operation."
}
```

**Response (Password too short - 400):**

```json
{
  "error": "New password must be at least 8 characters long."
}
```

**Response (Failed - 500):**

```json
{
  "error": "Failed to prepare recovery. Please check the logs."
}
```

### `GET /api/wallet/recovery/funding_requirements`

Get backup owner funding requirements to complete wallet recovery process.

**Response (Success - 200):**

```json
{
  "balances": {
    "gnosis": {
      "0x...": {
        "0x0000000000000000000000000000000000000000": "1000000000000000000"
      }
    }
  },
  "total_requirements": {
    "gnosis": {
      "0x...": {
        "0x0000000000000000000000000000000000000000": "2000000000000000000"
      }
    }
  },
  "refill_requirements": {
    "gnosis": {
      "0x...": {
        "0x0000000000000000000000000000000000000000": "500000000000000000"
      }
    }
  },
  "is_refill_required": true,
  "pending_backup_owner_swaps": {
    "gnosis": ["0x..."]
  }
}
```

**Response (Failed - 500):**

```json
{
  "error": "Failed to retrieve recovery funding requirements. Please check the logs."
}
```

### `GET /api/wallet/recovery/status`

Get recovery status.

**Response (Success - 200):**

```json
{
  "id": "bundle_123",
  "wallets": [
    {
      "current_wallet": {
        "address": "0x...",
        "safes": {
          "gnosis": {
            "0x...": {
              "owners": ["0x...", "0x..."],
              "backup_owners": ["0x...", "0x..."],
              "owner_to_remove": null,
              "owner_to_add": null
            }
          },
          "base": {
            "0x...": {
              "owners": ["0x...", "0x..."],
              "backup_owners": ["0x...", "0x..."],
              "owner_to_remove": "0x...",
              "owner_to_add": "0x..."
            }
          }
        },
        "safe_chains": [
          "gnosis",
          "base"
        ],
        "ledger_type": "ethereum",
        "safe_nonce": 1234567890
      },
      "new_wallet": {
        "address": "0x...",
        "safes": {},
        "safe_chains": [],
        "ledger_type": "ethereum",
        "safe_nonce": 1234567890
      },
      "new_mnemonic": null
    },
  ],
  "status": "IN_PROGRESS",
  "all_safes_have_backup_owner": true,
  "consistent_safe_address": true,
  "consistent_backup_owner": true,
  "consistent_backup_owner_count": true,
  "prepared": true,
  "has_swaps": false,
  "has_pending_swaps": true,
  "num_safes": 2,
  "num_safes_with_new_wallet": 1,
  "num_safes_with_old_wallet": 1,
  "num_safes_with_both_wallets": 0
}
```

**Response (Failed - 500):**

```json
{
  "error": "Failed to retrieve recovery status. Please check the logs."
}
```

### `POST /api/wallet/recovery/complete`

Complete wallet recovery.

**Request Body:**

```json
{
  "require_consistent_owners": true
}
```

New MasterEOA (output from `POST /api/wallet/recovery/prepare`) must be an owner of all Safes where current (old) MasterEOA is an owner. Additionally, the flag `require_consistent_owners` enforces the following checks to proceed:

- Current (old) MasterEOA cannot be a Safe owner.
- All Safes must have two owners (new MasterEOA and a backup owner).
- All backup owners must match in all Safes.

**Response (Success - 200):**

```json
[
  {
    "address": "0x...",
    "ledger_type": "ethereum",
    "safe_chains": ["gnosis"],
    "safes": {
      "gnosis": "0x...",
      "base": "0x..."
    },
    "safe_chains": [
      "gnosis",
      "base"
    ],
    "ledger_type": "ethereum",
    "safe_nonce": 1234567890
  }
]
```

**Response (No account - 404):**

```json
{
  "error": "User account not found."
}
```

**Response (Logged in - 403):**

```json
{
  "error": "User must be logged out to perform this operation."
}
```

**Response (Bundle ID not provided - 400):**

```json
{
  "error": "Failed to complete recovery: 'bundle_id' must be a non-empty string."
}
```

**Response (Bundle does not exist - 404):**

```json
{
  "error": "Failed to complete recovery: Recovery bundle bundle_123 does not exist."
}
```

**Response (Bundle already executed - 400):**

```json
{
  "error": "Failed to complete recovery: Recovery bundle bundle_123 has been executed already."
}
```

**Response (Invalid password - 400):**

```json
{
  "error": "Failed to complete recovery: Password is not valid."
}
```

**Response (Missing owner - 400):**

```json
{
  "error": "Failed to complete recovery: Incorrect owners. Wallet 0x... is not an owner of Safe 0x... on <chain>."
}
```

**Response (Inconsistent owners - 400):**

Only if `require_consistent_owners = true`.

```json
{
  "error": "Failed to complete recovery: Inconsistent owners. Current wallet 0x... is still an owner of Safe 0x... on <chain>."
}
```

**Response (Inconsistent owners - 400):**

Only if `require_consistent_owners = true`.

```json
{
  "error": "Failed to complete recovery: Inconsistent owners. Safe 0x... on <chain> has <N> != 2 owners."
}
```

**Response (Inconsistent owners - 400):**

Only if `require_consistent_owners = true`.

```json
{
  "error": "Failed to complete recovery: Inconsistent owners. Backup owners differ across Safes on chains <chain_1>, <chain_2>. Found backup owners: 0x..., 0x... ."
}
```

**Response (Failed - 500):**

```json
{
  "error": "Failed to complete recovery. Please check the logs."
}
```

## Safe Management

### `GET /api/wallet/safe/{chain}`

Get the safe address for a specific chain.

**Response (Success - 200):**

```json
{
  "safe": "0x..."
}
```

**Response (No wallet - 404):**

```json
{
  "error": "No Master EOA found for this chain."
}
```

**Response (No safe - 404):**

```json
{
  "error": "No Master Safe found for this chain."
}
```

### `POST /api/wallet/safe`

Create or ensure a Gnosis Safe exists for the specified chain and fund it if needed.

The endpoint automatically skips Safe creation if one already exists for the chain. It will only perform transfers if additional funds are required (or if excess assets should be swept when `transfer_excess_assets` is enabled).

**Backup owner of a new Safe.** Checked only when the chain has no Master Safe yet; an existing Safe ignores `backup_owner`. Addresses are compared checksummed.

| Linked backup owner (`canonical_backup_owner`) | `backup_owner` sent | Result |
|---|---|---|
| set | none, or the linked one | the linked one |
| set | any other | `400` `BACKUP_OWNER_NOT_LINKED` |
| none | a backup owner of any existing Master Safe | that one |
| none | any other | `400` `BACKUP_OWNER_NOT_LINKED` |
| none | none | the backup owner every existing Master Safe shares; `400` `BACKUP_OWNER_NOT_LINKED` if they differ, one has none, or there are no Safes |
| none | any, but an existing Safe's owners cannot be read, or read as none | `503` `BACKUP_OWNER_CHECK_FAILED`; nothing is created |

A sent or linked backup owner that is not an address, or is the Master EOA, is `400` `BACKUP_OWNER_INVALID`. A refusal is returned before any transaction.

**Important note on transactions:**  
The endpoint only returns transaction hashes (`create_tx` and `transfer_txs`) for actions actually executed **during the current request**. If the Safe already exists and is sufficiently funded, no transactions are performed and the fields will be `null` / empty. The client is responsible for tracking transaction hashes across multiple calls if needed (e.g. for confirmation or monitoring).

**Request Body:**

```json
{
  "chain": "gnosis",
  "backup_owner": "0x...",
  "initial_funds": {
    "0x0000000000000000000000000000000000000000": "1000000000000000000"
  }
}
```

**Request Body (with transfer excess assets):**

```json
{
  "chain": "gnosis", 
  "backup_owner": "0x...",
  "transfer_excess_assets": "true"
}
```

**Response (Safe created, funding - 200):**

```json
{
  "safe": "0x...",
  "create_tx": "0x...",
  "transfer_txs": {
    "0x0000000000000000000000000000000000000000": "0x..."
  },
  "transfer_errors": {},
  "message": "Safe created and funded successfully.",
  "status": "SAFE_CREATED_TRANSFER_COMPLETED"
}
```

**Response (Safe created, funding failed - 200):**

```json
{
  "safe": "0x...",
  "create_tx": "0x...",
  "transfer_txs": {
    "0x0000000000000000000000000000000000000000": "0x..."
  },
  "transfer_errors": {
    "0x0000000000000000000000000000000000000000": "0x..."
  },
  "message": "Safe created but some funding transactions failed.",
  "status": "SAFE_CREATED_TRANSFER_FAILED"
}
```

**Response (Safe exists, funding - 200):**

```json
{
  "safe": "0x...",
  "create_tx": null,
  "transfer_txs": {
    "0x0000000000000000000000000000000000000000": "0x..."
  },
  "transfer_errors": {},
  "message": "Safe already exists and funded successfully.",
  "status": "SAFE_EXISTS_TRANSFER_COMPLETED"
}
```

**Response (Safe exists, funding failed - 200):**

```json
{
  "safe": "0x...",
  "create_tx": null,
  "transfer_txs": {
    "0x0000000000000000000000000000000000000000": "0x..."
  },
  "transfer_errors": {
    "0x0000000000000000000000000000000000000000": "0x..."
  },
  "message": "Safe already exists but some funding transactions failed.",
  "status": "SAFE_EXISTS_TRANSFER_FAILED"
}
```

**Response (Safe exists, no funding needed - 200):**

```json
{
  "safe": null,
  "create_tx": null,
  "transfer_txs": {},
  "transfer_errors": {},
  "message": "Safe already exists and is sufficiently funded.",
  "status": "SAFE_EXISTS_ALREADY_FUNDED"
}
```

**Response (Safe creation failed - 200):**

```json
{
  "safe": null,
  "create_tx": null,
  "transfer_txs": {},
  "transfer_errors": {},
  "message": "Failed to create Safe.",
  "status": "SAFE_CREATION_FAILED"
}
```

**Response (Invalid request - 400):**

```json
{
  "error": "Only specify one of 'initial_funds' or 'transfer_excess_assets', but not both."
}
```

**Response (Backup owner refused - 400 / 503):**

`error` is fixed per `error_code`; the detail is logged, not returned.

```json
{
  "error": "This backup wallet can't be used for a new Pearl Safe.",
  "error_code": "BACKUP_OWNER_NOT_LINKED"
}
```

| `error_code` | Status | `error` |
|---|---|---|
| `BACKUP_OWNER_NOT_LINKED` | `400` | `"This backup wallet can't be used for a new Pearl Safe."` |
| `BACKUP_OWNER_INVALID` | `400` | `"The backup wallet address is not valid."` |
| `BACKUP_OWNER_CHECK_FAILED` | `503` | `"Couldn't check the backup wallet. Please try again."` — retryable |

**Response (No wallet - 404):**

```json
{
  "error": "No Master EOA found for this chain."
}
```

**Response (Not logged in - 401):**

```json
{
  "error": "User not logged in."
}
```

**Response (No account - 404):**

```json
{
  "error": "User account not found."
}
```

### `PUT /api/wallet/safe`

Update safe settings, such as backup owner. Omitting `backup_owner` removes the current one.

`password` is required: a missing one is a `400`, a wrong one a `401`, and one the [password attempt limit](#password-attempt-limit) refuses a `429`.

**Request Body:**

```json
{
  "chain": "gnosis",
  "backup_owner": "0x...",
  "password": "your_password"
}
```

**Response (Success - 200):**

```json
{
  "wallet": {
    "address": "0x...",
    "ledger_type": "ethereum",
    "safe_chains": ["gnosis"],
    "safes": {
      "gnosis": "0x..."
    }
  },
  "chain": "gnosis",
  "backup_owner_updated": true,
  "message": "Backup owner updated successfully"
}
```

**Response (No changes - 200):**

```json
{
  "wallet": {
    "address": "0x...",
    "ledger_type": "ethereum",
    "safe_chains": ["gnosis"],
    "safes": {
      "gnosis": "0x..."
    }
  },
  "chain": "gnosis",
  "backup_owner_updated": false,
  "message": "Backup owner is already set to this address"
}
```

**Response (No account - 404):**

```json
{
  "error": "User account not found."
}
```

**Response (No chain specified - 400):**

```json
{
  "error": "'chain' is required."
}
```

**Response (No wallet - 400):**

```json
{
  "error": "No Master EOA found for this chain."
}
```

**Response (Not logged in - 401):**

```json
{
  "error": "User not logged in."
}
```

#### Bulk path: `chain: "all"`

When `chain` is `"all"` the call sets the **canonical backup owner** across every chain
where the Master Safe exists. `password` is required.

`backup_owner` is stored checksummed; with no Master Safe yet, that is all the call does. With
`chain: "all"`, with or without Master Safes, an address that is not valid, or is the Master
EOA, is refused with `400` `BACKUP_OWNER_INVALID`, and nothing is stored or sent:

```json
{
  "error": "The backup wallet address is not valid.",
  "error_code": "BACKUP_OWNER_INVALID"
}
```

**Request Body:**

```json
{
  "chain": "all",
  "backup_owner": "0xNewBackupAddress",
  "password": "..."
}
```

**Response (Success - 200):**

```json
{
  "canonical_backup_owner": "0xNewBackupAddress",
  "all_succeeded": true,
  "results": [
    {
      "chain": "gnosis",
      "safe": "0x...",
      "success": true,
      "error": null
    }
  ]
}
```

**Response (Missing password - 400):**

```json
{
  "error": "'password' is required."
}
```

**Response (Wrong password - 401):**

```json
{
  "error": "Invalid password."
}
```

**Response (Too many attempts - 429):** see [Password attempt limit](#password-attempt-limit).

**Response (Already linked - 409):**

```json
{
  "error": "Wallet Already Linked"
}
```

---

### `GET /api/wallet/safe/backup_owner/status`

Returns the **canonical backup owner** and its sync state relative to each chain's
on-chain Safe.

**Response (Success - 200):**

```json
{
  "canonical_backup_owner": "0xAbcDef...",
  "all_chains_synced": true,
  "any_backup_missing": false,
  "existing_backup_on_any_chain": true,
  "chains": [
    {
      "chain": "gnosis",
      "safe": "0xSafeAddress",
      "current_backup_owner": "0xAbcDef...",
      "is_synced": true
    }
  ],
  "chains_without_safe": []
}
```

**Field notes:**

| Field | Type | Description |
|-------|------|-------------|
| `canonical_backup_owner` | `string \| null` | The designated canonical backup address, or `null` if never set |
| `all_chains_synced` | `bool` | `true` when every chain's on-chain backup matches the canonical |
| `any_backup_missing` | `bool` | `true` when at least one chain has no backup owner on-chain |
| `existing_backup_on_any_chain` | `bool` | `true` when at least one chain has any on-chain backup, even if `canonical_backup_owner` is `null`.  Use this to distinguish "never had a backup" from "has an existing on-chain backup but canonical not yet designated". |
| `chains[].is_synced` | `bool` | Whether the chain's current on-chain backup matches the canonical |

---

### `POST /api/wallet/safe/backup_owner/sync`

Applies the canonical backup owner to any chains that are currently out of sync.

**Request Body:**

```json
{
  "password": "..."
}
```

**Response (Success - 200):**

```json
{
  "canonical_backup_owner": "0xAbcDef...",
  "all_succeeded": true,
  "results": [
    {
      "chain": "gnosis",
      "safe": "0x...",
      "success": true,
      "error": null
    }
  ]
}
```

## Service Management

### `GET /api/v2/services`

Get all valid services.

**Response (Success - 200):**

```json
[
  {
    "name": "My Service",
    "version": 9,
    "service_config_id": "service_123",
    "service_public_id": "valory/service_123:0.1.0",
    "package_path": "package",
    "hash": "bafybei...",
    "hash_history": {
      "1756295395": "bafybei..."
    },
    "agent_release": {
      "is_aea": true,
      "repository": {
        "owner": "org",
        "name": "repo",
        "version": "v0.0.100"
      }
    },
    "agent_addresses": [
      "0x8EA6C20bcC4cCBE59463F579c363732D66F804F9"
    ],
    "home_chain": "gnosis",
    "chain_configs": {
      "gnosis": {
        "ledger_config": {
          "rpc": "https://rpc.gnosis.gateway.fm",
          "chain": "gnosis"
        },
        "chain_data": {
          "instances": ["0x..."],
          "token": "123",
          "multisig": "0x...",
          "staked": true,
          "on_chain_state": 3,
          "user_params": {
            "staking_program_id": "pearl_alpha",
            "nft": "bafybei...",
            "threshold": 1,
            "use_staking": true,
            "use_mech_marketplace": false,
            "cost_of_bond": "10000000000000000000",
            "fund_requirements": {
              "0x0000000000000000000000000000000000000000": {
                "agent": "100000000000000000",
                "safe": "500000000000000000"
              }
            }
          }
        }
      }
    },
    "description": "Service description",
    "env_variables": {
      "ENV_VAR_NAME": {
        "name": "Environment Variable Name",
        "description": "Description of the environment variable",
        "value": "Value of the environment variable",
        "provision_type": "fixed/computed/user"
      }
    }
  }
]
```

### `GET /api/v2/services/validate`

Check if all the services are valid and can be deployed.

**Response (Success - 200):**

```json
{
  "service_config_id1": true,
  "service_config_id2": true,
  "service_config_id3": false,
  "service_config_id4": "newer_version"
}
```

- `true`: readable; `GET /api/v2/services` lists only these
- `false`: cannot be read
- `"newer_version"`: its `config.json` has a higher `version` than this middleware supports

### `GET /api/v2/services/deployment`

Get all services deployment information.

**Response (Success - 200):**

```json
{
  "service_config_id1": {
    "status": 3,  // DEPLOYED
    "nodes": {
      "agent": ["service_abci_0"],
      "tendermint": ["service_tm_0"]
    },
    "healthcheck": {
      "agent_health": {},
      "is_healthy": true,
      "is_tm_healthy": true,    
      "is_transitioning_fast": true,
      "period": 123,
      "reset_pause_duration": 30,
      "rounds": ["round_1", "round_2", "round_3"],
      "rounds_info": {},
      "seconds_since_last_transition": 12.34,
      "age_seconds": 4.1
    },
    "agent_liveness": {
      "is_alive": true,
      "reason": null,
      "last_checked_at": 1788940512.0,
      "last_healthy_at": 1788940512.0,
      "consecutive_failures": 0,
      "restarts_since_last_healthy": 0
    }
  },
  "service_config_id2": {
    "status": 1,  // BUILT
    "nodes": {
      "agent": [],
      "tendermint": []
    },
    "healthcheck": {},
    "agent_liveness": {
      "is_alive": false,
      "reason": "not_monitored",
      "last_checked_at": null,
      "last_healthy_at": null,
      "consecutive_failures": 0,
      "restarts_since_last_healthy": 0
    }
  },
  "service_config_id3": {
    "status": 1,  // BUILT
    "nodes": {
      "agent": [],
      "tendermint": []
    },
    "healthcheck": {},
    "agent_liveness": {
      "is_alive": false,
      "reason": "not_monitored",
      "last_checked_at": null,
      "last_healthy_at": null,
      "consecutive_failures": 0,
      "restarts_since_last_healthy": 0
    }
  }
}
```

`healthcheck.age_seconds` is the age of the on-disk healthcheck snapshot in
seconds. It is absent when no snapshot exists (`healthcheck` is `{}`) or when
the snapshot could not be read (`healthcheck` carries an `error` key).

`agent_liveness` reports whether the agent process is actually alive, as opposed
to `status`, which records the last deployment transition the middleware
performed. `reason` is `null` when `is_alive` is `true`, and otherwise one of:

| `reason` | Meaning |
|---|---|
| `agent_process_exited` | The health probe is failing and `agent.pid` is absent or invalid. |
| `agent_reported_unhealthy` | The agent answered the health probe, promptly and well-formed, and reported itself unhealthy. It is running and serving HTTP; its own view of its progress is what failed. The evidence is on the sibling `healthcheck` key — `is_tm_healthy`, `is_transitioning_fast` and `seconds_since_last_transition` — and in `cli.log`. |
| `agent_unresponsive` | The health probe is failing, the agent did not answer usefully, and the recorded agent process is live. |
| `evicted_cannot_restake` | The service is evicted on-chain, the middleware could not clear the eviction, and stopped the service rather than restarting into the same condition. |
| `not_monitored` | No health-check job is running for this service — it is not the running instance, or `HEALTH_CHECKER_OFF=1`. |
| `port_in_use` | A health-check restart failed because another program holds a port the service needs, and the middleware left the service stopped rather than retrying. Health checking ends with it, so nothing will move this service off this value until the operator starts it again. |
| `stopped_by_failfast` | The middleware restarted the service too many times inside its failfast window and stopped it rather than restarting again. Health checking ends with it, so nothing will move this service off this value until the operator starts it again. |

Clients that do not read `agent_liveness` are unaffected. A client that renders
"agent is not running" must not read `is_alive` on its own. Two values mean
**unknown**, not "not alive", and a client that treats either as "not alive"
reports a running agent as down:

- a **missing** `agent_liveness` — an older middleware that does not send the field;
- `reason: "not_monitored"` — present, and carrying `is_alive: false`, but it only
  says nothing is probing this service. The middleware falls back to the agent PID
  file here, and that probe matches on process names, so a healthy agent can land
  on this value.

The reasons that do positively establish the agent is not healthy are
`agent_process_exited`, `agent_reported_unhealthy`, `agent_unresponsive`,
`evicted_cannot_restake`, `port_in_use` and `stopped_by_failfast`. Of those,
`agent_reported_unhealthy` is the one where the agent process is demonstrably up
and answering — a client rendering "agent is not running" should treat it as "not
making progress", not as "down".

`stopped_by_failfast`, `evicted_cannot_restake` and `port_in_use` are the three
that describe a service the middleware has deliberately left stopped. All three
are terminal until the operator acts: nothing restarts a health-check job after
any of them, so none of these values will change on its own.

### `GET /api/v2/service/{service_config_id}`

Get a specific service.

**Response (Success - 200):**

```json
{
  "name": "My Service",
  "version": 9,
  "service_config_id": "service_123",
  "service_public_id": "valory/service_123:0.1.0",
  "package_path": "package",
  "hash": "bafybei...",
  "hash_history": {
    "1756295395": "bafybei..."
  },
  "agent_release": {
    "is_aea": true,
    "repository": {
      "owner": "org",
      "name": "repo",
      "version": "v0.0.100"
    }
  },
  "agent_addresses": [
    "0x8EA6C20bcC4cCBE59463F579c363732D66F804F9"
  ],
  "home_chain": "gnosis",
  "chain_configs": {
    "gnosis": {
      "ledger_config": {
        "rpc": "https://rpc.gnosis.gateway.fm",
        "chain": "gnosis"
      },
      "chain_data": {
        "instances": ["0x..."],
        "token": "123",
        "multisig": "0x...",
        "staked": true,
        "on_chain_state": 3,
        "user_params": {
          "staking_program_id": "pearl_alpha",
          "nft": "bafybei...",
          "threshold": 1,
          "use_staking": true,
          "use_mech_marketplace": false,
          "cost_of_bond": "10000000000000000000",
          "fund_requirements": {
            "0x0000000000000000000000000000000000000000": {
              "agent": "100000000000000000",
              "safe": "500000000000000000"
            }
          }
        }
      }
    }
  },
  "description": "Service description",
  "env_variables": {
    "ENV_VAR_NAME": {
      "name": "Environment Variable Name",
      "description": "Description of the environment variable",
      "value": "Value of the environment variable",
      "provision_type": "fixed/computed/user"
    }
  }
}
```

**Response (Service not found - 404):**

```json
{
  "error": "Service service_123 not found"
}
```

### `GET /api/v2/service/{service_config_id}/deployment`

Get service deployment information.

**Response (Success - 200):**

```json
{
  "status": 3,  // DEPLOYED
  "nodes": {
    "agent": ["service_abci_0"],
    "tendermint": ["service_tm_0"]
  },
  "healthcheck": {
    "agent_health": {},
    "is_healthy": true,
    "is_tm_healthy": true,    
    "is_transitioning_fast": true,
    "period": 123,
    "reset_pause_duration": 30,
    "rounds": ["round_1", "round_2", "round_3"],
    "rounds_info": {},
    "seconds_since_last_transition": 12.34,
    "age_seconds": 4.1
  },
  "agent_liveness": {
    "is_alive": true,
    "reason": null,
    "last_checked_at": 1788940512.0,
    "last_healthy_at": 1788940512.0,
    "consecutive_failures": 0,
    "restarts_since_last_healthy": 0
  }
}
```

See `GET /api/v2/services/deployment` above for the `agent_liveness` and
`healthcheck.age_seconds` fields.

**Response (Success with empty healthcheck - 200):**

```json
{
  "status": 1,  // BUILT
  "nodes": {
    "agent": [],
    "tendermint": []
  },
  "healthcheck": {},
  "agent_liveness": {
    "is_alive": false,
    "reason": "not_monitored",
    "last_checked_at": null,
    "last_healthy_at": null,
    "consecutive_failures": 0,
    "restarts_since_last_healthy": 0
  }
}
```

**Response (Success with healthcheck error - 200):**

```json
{
  "status": 3,  // DEPLOYED
  "nodes": {
    "agent": ["service_abci_0"],
    "tendermint": ["service_tm_0"]
  },
  "healthcheck": {
    "error": "Error reading healthcheck.json: [Errno 2] No such file or directory"
  },
  "agent_liveness": {
    "is_alive": false,
    "reason": "agent_process_exited",
    "last_checked_at": 1788940512.0,
    "last_healthy_at": 1788940031.0,
    "consecutive_failures": 47,
    "restarts_since_last_healthy": 5
  }
}
```

**Response (Service not found - 404):**

```json
{
  "error": "Service service_123 not found"
}
```

### `GET /api/v2/service/{service_config_id}/agent_performance`

Get agent performance information.

**Response (Success - 200):**

```json
{
  "last_activity": {
    "title": "Last activity title",
    "description": "Last activity description",
  },
  "last_chat_message": "Agent last chat message",
  "metrics": [
    {
      "description": "Metric description",
      "is_primary": true,
      "name": "Metric name",
      "value": "Metric value"
    }
  ],
  "timestamp": 1234567890
}
```

**Response (Success with empty agent performance - 200):**

```json
{
  "last_activity": null,
  "last_chat_message": null,
  "metrics": [],
  "timestamp": null
}
```

**Response (Service not found - 404):**

```json
{
  "error": "Service service_123 not found"
}
```

### `GET /api/v2/service/{service_config_id}/feed`

Get a page of the agent's feed: the events and chat messages the agent appends to `feed.jsonl` in its persistent storage (`STORE_PATH`). The file is read whatever the deployment status, so a stopped agent's history is returned too. Lines that don't parse (e.g. a line the agent is still writing) are skipped.

**Query Parameters:**

- `before` (optional, integer): only return entries with a smaller `id`. Omit it for the newest entries.
- `limit` (optional, integer, 1-50, default 20): the maximum number of entries to return.

**Response (Success - 200):**

Entries are returned oldest first. `has_more` is `true` when older entries exist; pass the first entry's `id` as `before` to get them.

```json
{
  "entries": [
    {
      "id": 41,
      "ts": 1760000000,
      "kind": "event",
      "type": "trade_placed",
      "title": "Placed a trade",
      "fields": [
        {"label": "Market", "value": "Will it rain tomorrow?", "url": "https://..."},
        {"label": "AI confidence", "value": "93%"}
      ]
    },
    {
      "id": 42,
      "ts": 1760000060,
      "kind": "message",
      "role": "user",
      "text": "Why did you place that trade?",
      "client_id": "3f1c..."
    }
  ],
  "has_more": true
}
```

**Response (Success with no feed yet - 200):**

```json
{
  "entries": [],
  "has_more": false
}
```

**Response (Invalid query - 400):**

```json
{
  "error": "'limit' must be between 1 and 50."
}
```

**Response (Service not found - 404):**

```json
{
  "error": "Service service_123 not found"
}
```

### `POST /api/v2/service/{service_config_id}/chat`

Send a chat message to the service's agent. The request is forwarded to the agent's `POST /api/v1/chat` only while the service's deployment status is `DEPLOYED`, and waits up to 60 seconds for the reply. The agent's status code and body are returned unchanged.

**Request Body:**

```json
{
  "text": "Why did you place that trade?",
  "client_id": "3f1c..."
}
```

`client_id` is generated by the client; resend the same one to retry a message.

**Response (Success - 200, from the agent):**

```json
{
  "message": {"id": 42, "ts": 1760000060, "kind": "message", "role": "user", "text": "Why did you place that trade?", "client_id": "3f1c..."},
  "reply": {"id": 43, "ts": 1760000065, "kind": "message", "role": "agent", "text": "...", "client_id": "3f1c..."}
}
```

**Response (Agent errors - 402, 409, 429, 500, 503, from the agent):**

```json
{
  "error": "Error message from the agent"
}
```

**Response (Invalid request body - 400):**

```json
{
  "error": "'client_id': Field required"
}
```

**Response (Not logged in - 401):**

```json
{
  "error": "User not logged in."
}
```

**Response (Service not found - 404):**

```json
{
  "error": "Service service_123 not found"
}
```

**Response (Agent not running, unreachable or without chat support - 503):**

An agent that answers 400, 404 or 405 is treated as one without chat support.

```json
{
  "error": "The agent is not running."
}
```

```json
{
  "error": "The agent cannot be reached."
}
```

```json
{
  "error": "The agent does not support chat."
}
```

**Response (Agent did not reply within 60 seconds - 504):**

```json
{
  "error": "The agent did not reply in time."
}
```

### `GET /api/v2/service/{service_config_id}/funding_requirements`

Get service funding requirements by asking the agent also.

Notes:

- If `agent_funding_in_progress` is `true`, then `agent_funding_requests` might reflect an inaccurate value, as the agent might not have had time to receive funds and reconsider new funding requests.
- If `agent_funding_requests_cooldown` is `true`, it means a recent call to `/api/v2/service/{service_config_id}/fund` has occurred. Agent requests are ignored during the cooldown period, and the `agent_funding_requests` dictionary will be empty. The default cooldown period is 5 minutes. 

**Response (Success - 200):**

```json
{
  "balances": {
    "gnosis": {
      "0x...": {
        "0x0000000000000000000000000000000000000000": "1000000000000000000"
      }
    }
  },
  "bonded_assets": {
    "gnosis": {
      "0x0000000000000000000000000000000000000000": "500000000000000000"
    }
  },
  "total_requirements": {
    "gnosis": {
      "0x...": {
        "0x0000000000000000000000000000000000000000": "2000000000000000000"
      }
    }
  },
  "refill_requirements": {
    "gnosis": {
      "0x...": {
        "0x0000000000000000000000000000000000000000": "500000000000000000"
      }
    }
  },
  "protocol_asset_requirements": {
    "gnosis": {
      "0x0000000000000000000000000000000000000000": "1000000000000000000"
    }
  },
  "agent_funding_requests": {
    "gnosis": {
      "0x...": {
        "0x0000000000000000000000000000000000000000": "500000000000000000"
      }
    }
  },
  "is_refill_required": true,
  "allow_start_agent": true,
  "agent_funding_requests_cooldown": false,
  "agent_funding_in_progress": false,
}
```

**Response (Service not found - 404):**

```json
{
  "error": "Service service_123 not found"
}
```

### `GET /api/v2/service/{service_config_id}/prestart_check`

Check whether a service can reach the hosts it needs from this machine's network before it starts. What to check is declared by the agent's own package, under `deployment.prestart_check` in the service document of its `service.yaml`; the middleware knows no agent-specific hosts:

```yaml
deployment:
  prestart_check:
    hosts:
      - ${POLYMARKET_CLOB_HOST:str:https://clob.polymarket.com}
      - https://data-api.polymarket.com
    issue:
      code: polymarket_unreachable
      title: Can't reach Polymarket
      description: Polystrat can't connect to Polymarket's trading service ...
```

`hosts` is resolved with the service's env variables (an empty value keeps the declared default). The middleware sends a `HEAD` to every host in parallel, without following redirects and with the runtime CA bundle the agent gets. Any HTTP answer counts as reachable. A connection error other than TLS (a reset, a refused connection, a failed DNS lookup) is retried up to twice at once; a timeout, TLS or other request error is not. A host with no answer within 10 s of the check's start counts as unreachable, so the check takes at most about 10 s. It never downloads, reads or launches the agent runner. It runs only when called; the start endpoint does not run it, and the result is never cached.

| `status` | Meaning | Start |
|---|---|---|
| `passed` | Every declared host answered | allowed |
| `failed` | A declared host did not answer; `issues` holds the package's declared `issue` | blocked |
| `not_supported` | The package declares no `prestart_check`, so there is nothing to check | allowed |
| `error` | The check could not complete: the package's `service.yaml` is missing or unreadable, its `prestart_check` block is malformed (no non-empty `hosts` list, an `issue` without text `code`, `title` and `description`, or a host placeholder with neither a value nor a default), a declared host is not a valid URL, or an unexpected failure. The cause is logged | blocked |

`issues` is empty unless `status` is `failed`.

**Response (Success - 200):**

```json
{
  "status": "failed",
  "issues": [
    {
      "code": "polymarket_unreachable",
      "title": "Can't reach Polymarket",
      "description": "Polystrat can't connect to Polymarket's trading service from this network, so it can't place bets. Start the agent again once Polymarket is reachable from this network."
    }
  ]
}
```

**Response (Service not found - 404):**

```json
{
  "error": "Service service_123 not found"
}
```

### `GET /api/v2/service/{service_config_id}/refill_requirements`

Get service refill requirements.

**Response (Success - 200):**

```json
{
  "balances": {
    "gnosis": {
      "0x...": {
        "0x0000000000000000000000000000000000000000": "1000000000000000000"
      }
    }
  },
  "bonded_assets": {
    "gnosis": {
      "0x0000000000000000000000000000000000000000": "500000000000000000"
    }
  },
  "total_requirements": {
    "gnosis": {
      "0x...": {
        "0x0000000000000000000000000000000000000000": "2000000000000000000"
      }
    }
  },
  "refill_requirements": {
    "gnosis": {
      "0x...": {
        "0x0000000000000000000000000000000000000000": "500000000000000000"
      }
    }
  },
  "protocol_asset_requirements": {
    "gnosis": {
      "0x0000000000000000000000000000000000000000": "1000000000000000000"
    }
  },
  "is_refill_required": true,
  "allow_start_agent": true
}
```

**Response (Service not found - 404):**

```json
{
  "error": "Service service_123 not found"
}
```

### `POST /api/v2/service`

Create a new service.

Token addresses in `fund_requirements` may be sent in any letter case. Every response that holds a service returns them in checksum spelling; an entry that isn't an address is returned as it was sent, and withdrawals skip it.

`agent_release` must name a release by a plain owner, repository name and tag, with a boolean `is_aea`, and each `configurations.<chain>.rpc`, if given, must be the RPC configured for that chain; otherwise the response is a `400`.

The service package must be a service of a trusted, published agent release named by `agent_release`, and every `env_variables` entry must be declared by the package and pass the [env rule](services-and-deployment.md#accepted-service-packages); otherwise the response is a `400` with `error_code` `SERVICE_PACKAGE_NOT_ALLOWED` or `ENV_VARIABLE_NOT_ALLOWED`. A release lookup GitHub does not answer returns the `502` below.

**Request Body:**

```json
{
  "name": "My Service",
  "version": 9,
  "service_config_id": "service_123",
  "service_public_id": "valory/service_123:0.1.0",
  "package_path": "package",
  "hash": "bafybei...",
  "hash_history": {
    "1756295395": "bafybei..."
  },
  "agent_release": {
    "is_aea": true,
    "repository": {
      "owner": "org",
      "name": "repo",
      "version": "v0.0.100"
    }
  },
  "agent_addresses": [
    "0x8EA6C20bcC4cCBE59463F579c363732D66F804F9"
  ],
  "home_chain": "gnosis",
  "chain_configs": {
    "gnosis": {
      "ledger_config": {
        "rpc": "https://rpc.gnosis.gateway.fm",
        "chain": "gnosis"
      },
      "chain_data": {
        "instances": ["0x..."],
        "token": "123",
        "multisig": "0x...",
        "staked": true,
        "on_chain_state": 3,
        "user_params": {
          "staking_program_id": "pearl_alpha",
          "nft": "bafybei...",
          "threshold": 1,
          "use_staking": true,
          "use_mech_marketplace": false,
          "cost_of_bond": "10000000000000000000",
          "fund_requirements": {
            "0x0000000000000000000000000000000000000000": {
              "agent": "100000000000000000",
              "safe": "500000000000000000"
            }
          }
        }
      }
    }
  },
  "description": "Service description",
  "env_variables": {
    "ENV_VAR_NAME": {
      "name": "Environment Variable Name",
      "description": "Description of the environment variable",
      "value": "Value of the environment variable",
      "provision_type": "fixed/computed/user"
    }
  }
}
```

**Response (Success - 200):**

```json
{
  "name": "My Service",
  "version": 9,
  "service_config_id": "service_123",
  "service_public_id": "valory/service_123:0.1.0",
  "package_path": "package",
  "hash": "bafybei...",
  "hash_history": {
    "1756295395": "bafybei..."
  },
  "agent_release": {
    "is_aea": true,
    "repository": {
      "owner": "org",
      "name": "repo",
      "version": "v0.0.100"
    }
  },
  "agent_addresses": [
    "0x8EA6C20bcC4cCBE59463F579c363732D66F804F9"
  ],
  "home_chain": "gnosis",
  "chain_configs": {
    "gnosis": {
      "ledger_config": {
        "rpc": "https://rpc.gnosis.gateway.fm",
        "chain": "gnosis"
      },
      "chain_data": {
        "instances": ["0x..."],
        "token": "123",
        "multisig": "0x...",
        "staked": true,
        "on_chain_state": 3,
        "user_params": {
          "staking_program_id": "pearl_alpha",
          "nft": "bafybei...",
          "threshold": 1,
          "use_staking": true,
          "use_mech_marketplace": false,
          "cost_of_bond": "10000000000000000000",
          "fund_requirements": {
            "0x0000000000000000000000000000000000000000": {
              "agent": "100000000000000000",
              "safe": "500000000000000000"
            }
          }
        }
      }
    }
  },
  "description": "Service description",
  "env_variables": {
    "ENV_VAR_NAME": {
      "name": "Environment Variable Name",
      "description": "Description of the environment variable",
      "value": "Value of the environment variable",
      "provision_type": "fixed/computed/user"
    }
  }
}
```

**Response (Not logged in - 401):**

```json
{
  "error": "User not logged in."
}
```

**Response (Service package download failed - 502):**

Returned when the agent release lookup fails (see [Accepted service packages](services-and-deployment.md#accepted-service-packages)), when the service package cannot be downloaded from the IPFS registry (certificate, network or registry error), or when the download fails verification against the requested CID. No service is created.

```json
{
  "error": "Failed to download the service package. Please check the logs.",
  "error_code": "SERVICE_PACKAGE_DOWNLOAD_FAILED"
}
```

**Response (Not a service of a trusted, accepted release - 400):**

```json
{
  "error": "The service package is not from a trusted, accepted agent release.",
  "error_code": "SERVICE_PACKAGE_NOT_ALLOWED"
}
```

**Response (Env variable refused - 400):**

```json
{
  "error": "A service environment variable is not allowed. Please check the logs.",
  "error_code": "ENV_VARIABLE_NOT_ALLOWED",
  "variable": "NAME"
}
```

### `PUT /api/v2/service/{service_config_id}` <br /> `PATCH /api/v2/service/{service_config_id}`

Update a service configuration. Use `PUT` for full updates and `PATCH` for partial updates.

If the body includes `agent_release`, it must name a release by a plain owner, repository name and tag, with a boolean `is_aea`. Each `configurations.<chain>.rpc`, if given, must be the RPC configured for that chain. Otherwise the response is a `400`.

The resulting hash and release are the body's `hash` and `agent_release`, or the stored ones when absent:

- When either differs from the stored one, the resulting hash must be a service of the resulting release, checked as described in [Accepted service packages](services-and-deployment.md#accepted-service-packages). Otherwise GitHub is not asked.
- Sent `env_variables` pass the [env rule](services-and-deployment.md#accepted-service-packages) against the package the service ends on. A `PUT` checks its full set and may drop variables; a `PATCH` checks the variables it sends.

Refusals are a `400` with `error_code` `SERVICE_PACKAGE_NOT_ALLOWED` or `ENV_VARIABLE_NOT_ALLOWED` (with `variable`), in the shapes shown for `POST /api/v2/service`, and leave the service unchanged. A failed release lookup, or a package that cannot be downloaded or does not match its CID, returns the `502` shown for `POST /api/v2/service`.

**Request Body:**

```json
{
  "name": "My Service",
  "version": 9,
  "service_config_id": "service_123",
  "package_path": "package",
  "hash": "bafybei...",
  "hash_history": {
    "1756295395": "bafybei..."
  },
  "agent_release": {
    "is_aea": true,
    "repository": {
      "owner": "org",
      "name": "repo",
      "version": "v0.0.100"
    }
  },
  "agent_addresses": [
    "0x8EA6C20bcC4cCBE59463F579c363732D66F804F9"
  ],
  "home_chain": "gnosis",
  "chain_configs": {
    "gnosis": {
      "ledger_config": {
        "rpc": "https://rpc.gnosis.gateway.fm",
        "chain": "gnosis"
      },
      "chain_data": {
        "instances": ["0x..."],
        "token": "123",
        "multisig": "0x...",
        "staked": true,
        "on_chain_state": 3,
        "user_params": {
          "staking_program_id": "pearl_alpha",
          "nft": "bafybei...",
          "threshold": 1,
          "use_staking": true,
          "use_mech_marketplace": false,
          "cost_of_bond": "10000000000000000000",
          "fund_requirements": {
            "0x0000000000000000000000000000000000000000": {
              "agent": "100000000000000000",
              "safe": "500000000000000000"
            }
          }
        }
      }
    }
  },
  "description": "Service description",
  "env_variables": {
    "ENV_VAR_NAME": {
      "name": "Environment Variable Name",
      "description": "Description of the environment variable",
      "value": "Value of the environment variable",
      "provision_type": "fixed/computed/user"
    }
  },
  "allow_different_service_public_id": false
}
```

For a chain the service already has, an entry in the template's `configurations` updates that chain's `user_params` and, when it carries `rpc`, its `ledger_config.rpc`. Its on-chain data (instances, token, multisig) is kept.

**Response (Success - 200):**

```json
{
  "name": "My Service",
  "version": 9,
  "service_config_id": "service_123",
  "package_path": "package",
  "hash": "bafybei...",
  "hash_history": {
    "1756295395": "bafybei..."
  },
  "agent_release": {
    "is_aea": true,
    "repository": {
      "owner": "org",
      "name": "repo",
      "version": "v0.0.100"
    }
  },
  "agent_addresses": [
    "0x8EA6C20bcC4cCBE59463F579c363732D66F804F9"
  ],
  "home_chain": "gnosis",
  "chain_configs": {
    "gnosis": {
      "ledger_config": {
        "rpc": "https://rpc.gnosis.gateway.fm",
        "chain": "gnosis"
      },
      "chain_data": {
        "instances": ["0x..."],
        "token": "123",
        "multisig": "0x...",
        "staked": true,
        "on_chain_state": 3,
        "user_params": {
          "staking_program_id": "pearl_alpha",
          "nft": "bafybei...",
          "threshold": 1,
          "use_staking": true,
          "use_mech_marketplace": false,
          "cost_of_bond": "10000000000000000000",
          "fund_requirements": {
            "0x0000000000000000000000000000000000000000": {
              "agent": "100000000000000000",
              "safe": "500000000000000000"
            }
          }
        }
      }
    }
  },
  "description": "Service description",
  "env_variables": {
    "ENV_VAR_NAME": {
      "name": "Environment Variable Name",
      "description": "Description of the environment variable",
      "value": "Value of the environment variable",
      "provision_type": "fixed/computed/user"
    }
  }
}
```

**Response (Service not found - 404):**

```json
{
  "error": "Service service_123 not found"
}
```

**Response (Not logged in - 401):**

```json
{
  "error": "User not logged in."
}
```

### `POST /api/v2/service/{service_config_id}`

Deploy and run a service.

**Response (Success - 200):**

```json
{
  "name": "My Service",
  "version": 9,
  "service_config_id": "service_123",
  "service_public_id": "valory/service_123:0.1.0",
  "package_path": "package",
  "hash": "bafybei...",
  "hash_history": {
    "1756295395": "bafybei..."
  },
  "agent_release": {
    "is_aea": true,
    "repository": {
      "owner": "org",
      "name": "repo",
      "version": "v0.0.100"
    }
  },
  "agent_addresses": [
    "0x8EA6C20bcC4cCBE59463F579c363732D66F804F9"
  ],
  "home_chain": "gnosis",
  "chain_configs": {
    "gnosis": {
      "ledger_config": {
        "rpc": "https://rpc.gnosis.gateway.fm",
        "chain": "gnosis"
      },
      "chain_data": {
        "instances": ["0x..."],
        "token": "123",
        "multisig": "0x...",
        "staked": true,
        "on_chain_state": 3,
        "user_params": {
          "staking_program_id": "pearl_alpha",
          "nft": "bafybei...",
          "threshold": 1,
          "use_staking": true,
          "use_mech_marketplace": false,
          "cost_of_bond": "10000000000000000000",
          "fund_requirements": {
            "0x0000000000000000000000000000000000000000": {
              "agent": "100000000000000000",
              "safe": "500000000000000000"
            }
          }
        }
      }
    }
  },
  "description": "Service description",
  "env_variables": {
    "ENV_VAR_NAME": {
      "name": "Environment Variable Name",
      "description": "Description of the environment variable",
      "value": "Value of the environment variable",
      "provision_type": "fixed/computed/user"
    }
  }
}
```

**Response (Service not found - 404):**

```json
{
  "error": "Service service_123 not found"
}
```

**Response (Fixed port held by another program - 409):**

```json
{
  "error": "Port 8716 is in use by another program (PID 1234 python3.13), so the deployment cannot start. Stop that program and try again."
}
```

**Response (Retired staking program - 409):**

Returned when a staked deploy's current on-chain staking program, or its target `staking_program_id`, is retired. A `no_staking` target is never refused. It is returned before any transaction. `error_code` is always `RETIRED_STAKING_PROGRAM`, and `staking_program_id` names the retired program. See [Retired staking programs](staking-and-onchain-model.md#retired-staking-programs) for what still deploys and when the service can switch.

```json
{
  "error": "Staking program omenstrat_iii is retired.",
  "error_code": "RETIRED_STAKING_PROGRAM",
  "staking_program_id": "omenstrat_iii"
}
```

**Response (Transaction would revert - 409):**

Returned when the deploy's Safe transaction was simulated as reverting, so it was not sent and no gas was spent. The cause is in the logs.

```json
{
  "error": "The on-chain transaction would revert, so it was not sent. Please check the logs.",
  "error_code": "TRANSACTION_WOULD_REVERT"
}
```

**Response (Agent Safe cannot get the recovery module - 409):**

A deployment that will reuse an Agent Safe stops when the Safe's recovery module is not enabled and cannot be enabled, and `error` says what to do.
- These stop with this 409 before any teardown, bond or deploy transaction (only recovery-module enable attempts are sent), so no bond is posted: a deployment that is not an update, of a service not yet deployed on-chain; an update folded into one batch, which makes a second enable attempt for the Safe's current owners before refusing; and a step-by-step update whose error is `RECOVERY_MODULE_NOT_ENABLED`.
- A step-by-step update whose Agent EOA's own enable transaction failed (`AGENT_COULD_NOT_ENABLE_RECOVERY_MODULE`) runs its teardown (unstake, terminate, unbond, Safe swap) first, also when it resumes one that stopped before the swap, and can still end with this 409 after it.
- A restart, or an update while the service cannot leave staking yet, sends no teardown and reuses no Safe, so neither a failed enable nor a gas shortfall on it stops it.

This happens when:
- the Agent EOA owns the Safe and its transaction to enable the module fails;
- the Agent EOA owns the Safe but its key cannot be loaded;
- the Master Safe owns the Safe and its transaction to enable the module fails;
- the Safe's owners are not the Agent EOA alone or the Master Safe alone;
- the module is still not enabled after a successful attempt.

`error_code` is `AGENT_COULD_NOT_ENABLE_RECOVERY_MODULE` for the first case, and `RECOVERY_MODULE_NOT_ENABLED` for the others. In the first case the message asks to fund the Agent EOA only when it could not pay for the transaction. The message names the Safe and the chain, and the account when one is involved. It never includes the underlying RPC or transaction error, which is logged only.

```json
{
  "error": "Could not enable the recovery module on the Agent Safe 0x... on gnosis, so the agent cannot use it. Make sure the Agent EOA 0x... holds enough gas on this chain, then try again.",
  "error_code": "AGENT_COULD_NOT_ENABLE_RECOVERY_MODULE"
}
```

**Response (Insufficient signer gas - 400):**

Returned when the Master EOA cannot pay for a transaction the deployment sends, including the Master Safe's transaction that enables the recovery module and, when the Agent Safe does not already have the recovery module, the Agent EOA's top-up before a step-by-step update swaps the Safe. If the Master Safe's own balance cannot cover that top-up, the top-up is skipped; the swap then fails with a 500, after the teardown, only if the Agent EOA cannot pay for it.

```json
{
  "error": "Failed to deploy service due to insufficient funds.",
  "error_code": "INSUFFICIENT_SIGNER_GAS",
  "chain": "gnosis",
  "prefill_amount_wei": "750000000000000000"
}
```

**Response (Not logged in - 401):**

```json
{
  "error": "User not logged in."
}
```

**Response (Internal server error - 500):**

```json
{
  "error": "Failed to deploy service. Please check the logs."
}
```

### `POST /api/v2/service/{service_config_id}/deployment/stop`

Stop a running service deployment locally.

**Response (Success - 200):**

```json
{
  "status": 5,  // STOPPED
  "nodes": {
    "agent": [],
    "tendermint": []
  },
  "path": "/path/to/service",
  "healthcheck": {}
}
```

**Response (Service not found - 404):**

```json
{
  "error": "Service service_123 not found"
}
```

**Response (Internal server error - 500):**

```json
{
  "error": "Internal server error. Please check the logs."
}
```

### `POST /api/v2/service/{service_config_id}/terminate_and_withdraw`

Terminates and unbonds a service on-chain, and withdraws all the funds from the agent safe and agent signer to the Master Safe.

**Response (Success - 200):**

```json
{
  "error": null,
  "message": "Terminate and withdraw successful"
}
```

**Response (Service not found - 404):**

```json
{
  "error": "Service service_123 not found"
}
```

**Response (Not logged in - 401):**

```json
{
  "error": "User not logged in."
}
```

**Response (Terminate and withdraw failed - 500):**

```json
{
  "error": "Failed to terminate and withdraw funds. Please check the logs."
}
```

### `GET /api/v2/service/{service_config_id}/safe_withdrawable_balance`

Get per-chain, per-token withdrawable balances for the Agent Safe. Native token balance is fully withdrawable (Safes do not pay their own gas — the signer EOA does). ERC20 balances are returned as-is, each token once, keyed by its address in checksum spelling.

**Response (Success - 200):**

```json
{
  "gnosis": {
    "withdrawable_amounts": {
      "0x0000000000000000000000000000000000000000": "1000000000000000000",
      "0xTokenAddress": "500000000000000000"
    }
  }
}
```

**Response (Service not found - 404):**

```json
{
  "error": "Service service_123 not found"
}
```

**Response (Not logged in - 401):**

```json
{
  "error": "User not logged in."
}
```

**Response (Failed - 500):**

```json
{
  "error": "Failed to get withdrawable balance. Please check the logs."
}
```

### `POST /api/v2/service/{service_config_id}/withdraw_safe`

Withdraw user-specified amounts from the Agent Safe to the Master Safe without stopping the agent. ERC20 tokens are transferred before native to avoid depleting gas. Empty or zero-amount requests are treated as a no-op (200). The operation is non-atomic across chains — if a multi-chain withdrawal fails partway, `succeeded_chains` reflects which chains completed.

**Request Body:**

```json
{
  "amounts": {
    "gnosis": {
      "0x0000000000000000000000000000000000000000": "500000000000000000",
      "0xTokenAddress": "250000000000000000"
    }
  }
}
```

**Response (Success - 200):**

```json
{
  "error": null,
  "message": "Funds withdrawn successfully.",
  "succeeded_chains": ["gnosis"]
}
```

**Response (Invalid request - 400):**

```json
{
  "error": "Invalid withdrawal request.",
  "detail": "Requested amount for 0x... on gnosis exceeds withdrawable balance.",
  "succeeded_chains": []
}
```

**Response (Insufficient signer gas - 400):**

```json
{
  "error": "Partial withdrawal failed due to insufficient signer gas.",
  "succeeded_chains": [],
  "error_code": "INSUFFICIENT_SIGNER_GAS",
  "chain": "gnosis",
  "prefill_amount_wei": "750000000000000000"
}
```

**Response (Not logged in - 401):**

```json
{
  "error": "User not logged in."
}
```

**Response (Service not found - 404):**

```json
{
  "error": "Service service_123 not found"
}
```

**Response (Failed - 500):**

```json
{
  "error": "Failed to withdraw funds. Please check the logs.",
  "succeeded_chains": []
}
```

### `POST /api/v2/service/{service_config_id}/fund`

Funds the agent or service Safe from Master Safe. Fails (409 - Request conflict) if a funding operation is already in progress.

**Request Body:**

```json
{
  "gnosis": {
    "0x...": {  // Agent EOA or service Safe
      "0x...": "1000000000000000000",  // token1: value
      "0x...": "1000000000000000000"   // token2: value
    }
  }
}
```

**Response (Success - 200):**

```json
{
  "error": null,
  "message": "Funded from Master Safe successfully"
}
```

**Response (Service not found - 404):**

```json
{
  "error": "Service service_123 not found"
}
```

**Response (Not logged in - 401):**

```json
{
  "error": "User not logged in."
}
```

**Response (Invalid address - 400):**

```json
{
  "error": "Failed to fund from Master Safe. Address 0x... is not an agent EOA or service Safe for service service_123."
}
```

**Response (Insufficient funds - 400):**

```json
{
  "error": "Failed to fund from Master Safe. Insufficient funds: (...)"
}
```

**Response (Funding already in progress - 409):**

```json
{
  "error": "Funding already in progress for service service_123."
}
```

**Response (Failed - 500):**

```json
{
  "error": "Failed to fund from Master Safe. Please check the logs."
}
```

## Service achievements

### `GET /api/v2/service/{service_config_id}/achievements`

Get service achievements notifications.

Query parameters:

- `include_acknowledged` (boolean, optional, default: `false`): Include acknowledged achievements.

**Response (Success - 200):**

```json
[
  {
    "achievement_id": "achievement_1",
    "acknowledged": false,
    "acknowledgement_timestamp": 0,
    "..."  # Achievement data
  },
  {
    "achievement_id": "achievement_2",
    "acknowledged": false,
    "acknowledgement_timestamp": 0,
    "..."  # Achievement data
  }
]
```

**Response (Service not found - 404):**

```json
{
  "error": "Service service_123 not found"
}
```

### `POST /api/v2/service/{service_config_id}/achievement/{achievement_id}/acknowledge`

Acknowledge a service achievement.

**Response (Success - 200):**

```json
{
  "error": null,
  "message": "Acknowledged achievement achievement_1 for service service_123 successfully."
}
```

**Response (Achievement already acknowledged - 400):**

```json
{
  "error": "Achievement achievement_1 was already acknowledged for service service_123."
}
```

**Response (Not logged in - 401):**

```json
{
  "error": "User not logged in."
}
```

**Response (Achievement not found - 404):**

```json
{
  "error": "Achievement achievement_1 does not exist for service service_123."
}
```

## Bridge Management

### `POST /api/bridge/bridge_refill_requirements`

Get bridge refill requirements for cross-chain transactions.

**Request Body:**

```json
{
  "bridge_requests": [
    {
      "from": {
        "chain": "ethereum",
        "address": "0x<Master EOA or Master Safe>",
        "token": "0x0000000000000000000000000000000000000000"
      },
      "to": {
        "chain": "gnosis",
        "address": "0x<Master EOA or Master Safe>",
        "token": "0x0000000000000000000000000000000000000000",
        "amount": "1000000000000000000"
      }
    }
  ],
  "force_update": false
}
```

`from.address` must be the Master EOA or the Master Safe on `from.chain`, and `to.address` the Master EOA or the Master Safe on `to.chain`.

**Response (Success - 200):**

```json
{
  "balances": {
    "ethereum": {
      "0x...": {
        "0x0000000000000000000000000000000000000000": "1000000000000000000"
      }
    }
  },
  "bridge_refill_requirements": {
    "ethereum": {
      "0x...": {
        "0x0000000000000000000000000000000000000000": "500000000000000000"
      }
    }
  },
  "bridge_total_requirements": {
    "ethereum": {
      "0x...": {
        "0x0000000000000000000000000000000000000000": "1500000000000000000"
      }
    }
  },
  "expiration_timestamp": 1234567890,
  "is_refill_required": true
}
```

**Response (Invalid parameters - 400):**
```json
{
  "error": "Invalid bridge request parameters."
}
```

**Response (Not logged in - 401):**
```json
{
  "error": "User not logged in."
}
```

### `POST /api/bridge/execute`

Execute bridge transaction.

**Request Body:**

```json
{
  "id": "bundle_123"
}
```

**Response (Success - 200):**

```json
{
  "id": "bundle_123",
  "bridge_request_status": [
    {
      "eta": 1234567890,
      "explorer_link": "https://gnosisscan.com/tx/0x...",
      "message": "Transaction executed successfully",
      "status": "EXECUTION_DONE",
      "tx_hash": "0x...",
    }
  ]
}
```

Individual bridge request status:

- `QUOTE_DONE`: A quote is available.
- `QUOTE_FAILED`: Failed to request a quote.
- `EXECUTION_PENDING`: Execution submitted and pending to be finalized.
- `EXECUTION_DONE`: Execution finalized successfully.<sup>&#8224;</sup>
- `EXECUTION_FAILED`: Execution failed.<sup>&#8224;</sup>
- `EXECUTION_UNKNOWN`: Execution unknown.

<sup>&#8224;</sup>Final status: bridge request status will not change after reaching this status.

**Response (Invalid bundle ID - 400):**

```json
{
  "error": "Invalid bundle ID or transaction failed."
}
```

**Response (Not logged in - 401):**

```json
{
  "error": "User not logged in."
}
```

**Response (Failed - 500):**

```json
{
  "error": "Failed to execute bridge transaction. Please check the logs."
}
```

### `GET /api/bridge/last_executed_bundle_id`

Get the last executed bundle ID.

**Response (Success - 200):**

```json
{
  "id": "bundle_123"
}
```

### `GET /api/bridge/status/{id}`

Get bridge transaction status.

**Response (Success - 200):**

```json
{
  "id": "bundle_123",
  "bridge_request_status": [
    {
      "eta": 1234567890,
      "explorer_link": "https://gnosisscan.com/tx/0x...",
      "message": "Transaction executed successfully",
      "status": "EXECUTION_DONE",
      "tx_hash": "0x...",
    }
  ]
}
```

Individual bridge request status:

- `QUOTE_DONE`: A quote is available.
- `QUOTE_FAILED`: Failed to request a quote.
- `EXECUTION_PENDING`: Execution submitted and pending to be finalized.
- `EXECUTION_DONE`: Execution finalized successfully.<sup>&#8224;</sup>
- `EXECUTION_FAILED`: Execution failed.<sup>&#8224;</sup>
- `EXECUTION_UNKNOWN`: Execution unknown.

<sup>&#8224;</sup>Final status: bridge request status will not change after reaching this status.

**Response (Invalid bundle ID - 400):**

```json
{
  "error": "Invalid bundle ID."
}
```

**Response (Failed - 500):**

```json
{
  "error": "Failed to get bridge status. Please check the logs."
}
```

## Funding Run

A funding run turns **one** user transfer of a supported token on a supported chain into the tokens Pearl needs on the destination chain. The user sends to `source.deposit_address`: the Master Safe for an exact `onboard`/`deposit` run (below), otherwise the Master EOA on the source chain; Pearl then bridges, swaps, creates the Master Safe if missing and moves the funds into it. USDC sources on Ethereum, Base, Optimism, Polygon and Arbitrum work from a zero native balance (EIP-7702 + ERC-4337, gas paid in USDC through Circle Paymaster). See [wallet-and-funding.md](wallet-and-funding.md#funding-run).

All routes return `401` (`{"error": "User not logged in."}`) when not logged in. Amounts are integer strings in base units; token `0x0000000000000000000000000000000000000000` is the chain's native token. The middleware returns kinds, tokens and amounts only; all user-facing copy is the app's.

### `GET /api/funding_run/sources`

The v1 source matrix (chain → accepted source tokens).

```json
{
  "sources": {
    "ethereum": ["0x0000000000000000000000000000000000000000", "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"],
    "base": ["0x0000000000000000000000000000000000000000", "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"],
    "optimism": ["0x0000000000000000000000000000000000000000", "0x0b2C639c533813f4Aa9D7837CAf62653d097Ff85"],
    "polygon": ["0x0000000000000000000000000000000000000000", "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359"],
    "arbitrum_one": ["0x0000000000000000000000000000000000000000", "0xaf88d065e77c8cC2239327C5EDb3A432268e5831"],
    "gnosis": ["0x0000000000000000000000000000000000000000"],
    "robinhood": ["0x0000000000000000000000000000000000000000"]
  }
}
```

### `POST /api/funding_run`

Create a run, or replace a run that is still `AWAITING_DEPOSIT` / `QUOTE_FAILED` and has received no deposit (this is how the app's "Change" works).

**Request Body:**

```json
{
  "mode": "onboard",
  "source": { "chain": "base", "token": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913" },
  "destination": { "chain": "polygon" },
  "service_config_id": "sc-...",
  "deposit_amounts": null,
  "backup_owner": "0x..."
}
```

- `mode`:
  - `onboard`: the target is the service's net shortfall on its home chain. Requires `service_config_id`; `destination.chain` must be the service's home chain.
  - `deposit`: requires `deposit_amounts` (`{"<token>": "<amount>"}`), the **amounts to add** to the Pearl Wallet on `destination.chain`; what it already holds is not netted. `service_config_id` is ignored.
  - `signer_gas`: tops up the Master EOA native reserve (`DEFAULT_EOA_TOPUPS`) on `destination.chain`; the same value as `prefill_amount_wei` in `INSUFFICIENT_SIGNER_GAS` errors.
- `backup_owner` is used only if the Master Safe has to be created (an `onboard` run, or a `deposit` run with a non-zero amount, with no Master Safe on `destination.chain`). It is then checked as in [`POST /api/wallet/safe`](#post-apiwalletsafe), and the run stores the backup owner the Safe will get, also when none is sent; a refusal is one of the `error_code`s under **Errors**. When the run creates no Safe, `backup_owner` is not stored, and one that is not an address is a plain `400`.
- `source.token` is one of `GET /api/funding_run/sources` for `source.chain`, or, in `onboard`/`deposit` mode, the run's single required token when `source.chain == destination.chain`, it is the only non-zero net target and the Master Safe exists on that chain. Any other token is a `400`.

If every net target is already met, the run is created directly as `COMPLETED` with empty `steps` and `to_receive`. The exception is an `onboard` run whose `destination.chain` has no Master Safe: it is created as `PROCESSING` with only the hidden `SAFE_AND_TRANSFER` step, `quote: null` and empty `to_receive`, and the background loop creates the Safe and moves the excess into it. The Safe's creation gas comes out of that excess, so the Safe can land short by that gas; the next `onboard` run quotes the gap.

**Response (Success - 200):** the run object, which every run route returns:

```json
{
  "id": "fr-3f2a...",
  "mode": "onboard",
  "status": "AWAITING_DEPOSIT",
  "source": { "chain": "base", "token": "0x8335...", "symbol": "USDC", "decimals": 6, "deposit_address": "0x<MasterEOA>" },
  "destination": { "chain": "polygon", "wallet": "master_safe" },
  "service_config_id": "sc-...",
  "backup_owner": "0x...",
  "quote": { "required_amount": "15000000", "received_amount": "4000000", "outstanding_amount": "11000000", "eta_seconds": 180, "quoted_at": 1790592071, "next_refresh_at": 1790592251, "exact": false },
  "quote_message": null,
  "to_receive": [ { "token": "0x0000...", "symbol": "POL", "amount": "6000000000000000000" } ],
  "steps": [
    { "id": "receive", "kind": "RECEIVE", "status": "PENDING", "token": "0x8335...", "amount": "15000000", "tx_hash": null, "explorer_link": null, "started_at": null, "finished_at": null, "is_slow": false, "visible": true },
    { "id": "bridge", "kind": "BRIDGE", "status": "PENDING", "...": "..." },
    { "id": "native", "kind": "NATIVE", "status": "PENDING", "...": "..." },
    { "id": "swap:0xFEF5...", "kind": "SWAP", "status": "PENDING", "...": "..." },
    { "id": "safe", "kind": "SAFE_AND_TRANSFER", "status": "PENDING", "visible": false, "...": "..." },
    { "id": "clear_delegation", "kind": "CLEAR_DELEGATION", "status": "PENDING", "visible": false, "...": "..." }
  ],
  "error": null
}
```

- Run `status` ∈ `AWAITING_DEPOSIT | QUOTE_FAILED | PROCESSING | FAILED | COMPLETED | CANCELLED`; step `status` ∈ `PENDING | PROCESSING | DONE | FAILED`.
- `quote.required_amount` is what the user is asked to send for this run and `quote.received_amount` what they have sent; `outstanding_amount` is the difference, and `0` once the `RECEIVE` step is `DONE` (any unused buffer is not owed). Source-token funds the Master EOA already held when the run was created lower `required_amount` and are never counted in `received_amount`, so `received_amount > 0` means a deposit arrived. The `RECEIVE` step's `amount` equals `required_amount`, and what was received once it is `DONE`.
- `quote.exact` is `true` for a run needing no bridge or swap: a single net target funded with that token on its own chain (in `onboard`/`deposit` only for a non-native target and when the Master Safe exists there, since native may include the Master EOA reserve). Its `required_amount` is exactly the target, its `source.deposit_address` is the Master Safe (the Master EOA for `signer_gas`), it is never re-quoted (`refresh_quote` returns it unchanged) and its only step is `RECEIVE`. Otherwise `required_amount` includes a buffer for price movement (`FUNDING_RUN_BUFFER_BPS` per step kind present, on the amount asked before the USDC gas allowance). A deposit proceeds once it covers the quote without the buffer and still covers the final re-quote without it; whatever the deposit leaves after the requested tokens reaches the destination as native: Master EOA reserve first, the rest to the Master Safe. Funds held before the run are never swept.
- `quote` is `null` until a quote succeeded; `quote_message` is `"Couldn't get a quote"` while `QUOTE_FAILED` (the provider detail is logged, not returned), or `"<SYMBOL> can't be delivered to <Chain> yet"` when a target token has no route at all (`FUNDING_RUN_UNROUTABLE`: OLAS on Mode). Such a run is never quoted. The quote is refreshed every `next_refresh_at`; once the deposit covers the quote without its buffer the run re-quotes once more and moves to `PROCESSING`, after which the selection can no longer change.
- Step kinds: `RECEIVE` (the deposit arriving at the Master EOA), `BRIDGE` (the carrier moved to the destination chain; for a native source it is the only source-leg step), `NATIVE` (destination native for fees), one `SWAP` per remaining target token, then the hidden `SAFE_AND_TRANSFER` (non-exact `onboard`/`deposit` runs, and non-exact `signer_gas` runs when the Master Safe exists) and `CLEAR_DELEGATION` (USDC sources only). `is_slow` flags a step running well past its ETA.
- `to_receive` is the **net** delivery: the shortfall after existing balances (`onboard`, `signer_gas`) or the entered amounts (`deposit`); it can be empty. A token outside the known token maps gets its `symbol` from its on-chain ERC-20 `symbol()`, or `null` when that cannot be read.
- `service_config_id` is the service an `onboard` run funds, so the app can tell one agent's run from another's; `null` for `deposit` and `signer_gas`.
- `destination.wallet` is `master_safe` for `onboard`/`deposit` and `master_eoa` for `signer_gas`.
- `backup_owner` is the backup owner the run will create the Master Safe with, or `null` when the run creates none.
- `error` is `{"step_id", "message"}` when `FAILED`, plus `error_code` when the Safe step refused the backup owner (below). `message` is user-facing copy, never raw provider or RPC text (that is logged): `"Couldn't bridge to <Chain>"` (`BRIDGE`), `"Couldn't get <SYMBOL>"` (`NATIVE`, `SWAP`), `"Couldn't finish the transfer"` (anything else, or a `SWAP` whose token symbol cannot be read), or `"The transfer was sent but the bridge has not confirmed it yet. Try again in a few minutes."` when the outcome is not known yet. A hidden Safe/transfer failure is reported against the last visible step, with `"Couldn't finish the transfer"` unless the backup owner was refused (below). `CLEAR_DELEGATION` never sets `error` and never blocks `COMPLETED`.
- Before creating the Master Safe, the Safe step checks the run's `backup_owner` again. A refusal fails the step without creating the Safe, with `message` `"Couldn't create your Pearl Wallet"` and an `error_code`: `BACKUP_OWNER_CHANGED` (another backup owner is linked now), `BACKUP_OWNER_NOT_LINKED` (none is linked and the run's is on no existing Master Safe), `BACKUP_OWNER_CHECK_FAILED` (an existing Safe's owners could not be read) or `BACKUP_OWNER_INVALID`.

**Errors:** `400` / `503` with an `error_code` when a Master Safe would be created and its backup owner is refused: `400` carries `"Invalid funding run request."` with `BACKUP_OWNER_NOT_LINKED` or `BACKUP_OWNER_INVALID` (not an address, the Master EOA, or a linked backup owner that is not valid), `503` carries `"Couldn't check the backup wallet. Please try again."` with `BACKUP_OWNER_CHECK_FAILED`; no run is created. A `409` conflict is returned before the backup owner is checked. `400` a malformed body, an unsupported source chain/token (including a required-token source that does not qualify, see `source.token`), a missing `deposit_amounts`/`service_config_id`, a `deposit_amounts` token the Pearl Wallet does not hold on that chain, or an `onboard` destination that is not the service home chain; `409` while another run is `PROCESSING`/`FAILED`, or is waiting and has received a deposit. Every refusal carries one fixed `error` message per status (`"Invalid funding run request."`, `"Funding run not found."`, `"Funding run conflicts with the current run state."`); the detail is logged, not returned.

### `GET /api/funding_run/active`

The run object of the single non-terminal run. If there is none, the run that completed in the last 5 minutes (so the app can show the success modal after a restart); otherwise `null`. The app polls this route.

### `GET /api/funding_run/completed_onboard`

The latest `COMPLETED` `onboard` run of each service asked for, so the app can mark an agent's setup complete however long ago its run finished. Repeat `service_config_id` once per service: `?service_config_id=sc-1&service_config_id=sc-2`.

```json
{
  "runs": [
    { "service_config_id": "sc-1", "run_id": "fr-3f2a...", "finished_at": 1790592071 }
  ]
}
```

- A service with no `COMPLETED` `onboard` run is omitted; `FAILED`, `CANCELLED` and unfinished runs never appear.
- `finished_at` is unix seconds.
- Served from an index in `active.json`, written as each run completes. Runs that completed before the index existed are added to it once after the update: by the background loop when it starts after login, or earlier by a read that finds the funding-run lock free. Until then they are omitted.

**Errors:** `400` when no `service_config_id` is given.

### `POST /api/funding_run/{id}/refresh_quote`

Re-quote now. Valid only in `AWAITING_DEPOSIT` / `QUOTE_FAILED`. No request body. An exact run waiting for its deposit is returned unchanged.

### `POST /api/funding_run/{id}/retry`

Resume a `FAILED` run at its failed step. After `BACKUP_OWNER_CHANGED`, the run's `backup_owner` becomes the backup owner linked now, and after `BACKUP_OWNER_INVALID` or `BACKUP_OWNER_NOT_LINKED` it does too when one is linked. After `BACKUP_OWNER_NOT_LINKED` with none linked, link the run's `backup_owner` first (`PUT /api/wallet/safe`, `chain: "all"`), then retry. A step whose on-chain effect has landed meanwhile (e.g. the Relay fill later succeeded) is reconciled instead of resent; only failed requests are re-quoted, and a swept source leg is re-swept against the current balance. A source-leg UserOperation that may still be included, or may already have been (the bundler still lists it; its EntryPoint nonce is used but neither the bundler nor the EntryPoint `UserOperationEvent` logs show it yet; or the lookup failed), is waited for again rather than replaced. One that stays unresolved for 30 minutes fails the run with the "not confirmed yet" message, so the user can retry.

### `DELETE /api/funding_run/{id}`

Cancel. Valid in `AWAITING_DEPOSIT` / `QUOTE_FAILED` until a deposit arrives, and in `FAILED` once nothing is still in flight, so a step that keeps failing does not block every later run. A waiting run is `409` once it has received a deposit; the balance is read at cancel time, so a deposit that landed after the app's last poll is not cancelled away, and a balance that cannot be read fails the request. A `FAILED` run is `409` while its source-leg UserOperation may still land, a sent request is still pending, or a failed request may still deliver (the cases where `retry` shows the "not confirmed yet" message). Funds stay in the Master EOA, on whichever chain the run left them, and count toward the next quote. Cancelling a `FAILED` USDC-source run queues the background delegation clearing.

**Errors (run routes):** `404` unknown run id; `409` wrong state for the action.

## Store Management

Persistent key-value store backed by `.operate/pearl_store.json`. The store migrates with the `.operate` folder, allowing app state to persist across machine moves. Supports dot-notation keys for nested objects (e.g. `trader.isInitialFunded`).

### `GET /api/store`

Get the full store contents.

**Response (Success - 200):**

```json
{
  "data": {
    "trader": {
      "isInitialFunded": true
    },
    "autoRun": {
      "enabled": false
    }
  }
}
```

Returns `{"data": {}}` on first run when the store is empty.

---

### `POST /api/store`

Set a key in the store. Supports dot-notation for nested keys (e.g. `trader.isInitialFunded`).

**Request Body:**

```json
{
  "key": "trader.isInitialFunded",
  "value": true
}
```

**Response (Success - 200):**

```json
{
  "success": true
}
```

**Response (Missing or invalid key - 400):**

```json
{
  "error": "Missing or invalid 'key' field."
}
```

**Response (Malformed key - 400):**

```json
{
  "error": "Invalid key: segments must be non-empty (no leading, trailing, or consecutive dots)."
}
```

---

### `DELETE /api/store/{key}`

Delete a key from the store. Supports dot-notation for nested keys (e.g. `trader.isInitialFunded`).

**Path Parameters:**

| Parameter | Type   | Description                              |
|-----------|--------|------------------------------------------|
| `key`     | string | Dot-notation key to delete (e.g. `trader.isInitialFunded`) |

**Response (Success - 200):**

```json
{
  "success": true
}
```
