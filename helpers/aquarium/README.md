# aquarium 🐟

There we contain facade code-wide singletons to easy work with some encryption methods.

If no keys in env setted up, it will just generate random keys each start up, so PLEASE be careful!! 

## Supported Encryption Methods:

- AES-128 / AES-192 / AES-256 (named Aether)
- fernet (named Ferret)
- blake (actually blake what we use but just much simpler)
