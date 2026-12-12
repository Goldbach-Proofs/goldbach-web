"""Persist checked reductions and their premises alongside a desk's lease ledger."""
import hashlib
import json
import os
import re
from threading import Lock
import time

MAX_DEPTH = 8
MAX_LIVE = 3
CREDIT_POINTS = 1
KINDS = ("prove", "cut", "refute")

# Claim policy for frozen cut IDs reviewed on the Joshi abc desk on 2026-11-30.
CUT_CLAIMS_CLOSED = frozenset({
    "L-joshi-abc-cut-000deb7cb0761ceb9375482d",
    "L-joshi-abc-cut-0119bae110d7953e0a45dd5d",
    "L-joshi-abc-cut-0309ca5f8596af58aa5cdb06",
    "L-joshi-abc-cut-054b06cc5fc92c4a444b27ae",
    "L-joshi-abc-cut-0930aede3b89b03e617e23c0",
    "L-joshi-abc-cut-0db92ec14225688a6e6fe976",
    "L-joshi-abc-cut-1042cf0a17d3aa3c18a486b6",
    "L-joshi-abc-cut-1391c322114c0bd1710d089c",
    "L-joshi-abc-cut-13c35d0048d24f50068ba08d",
    "L-joshi-abc-cut-1774e326716af39d3417e6d4",
    "L-joshi-abc-cut-1a4c18dc22328887bc9c78bf",
    "L-joshi-abc-cut-1d14596537e9f383969a3029",
    "L-joshi-abc-cut-1f98015fddb575abc952c8d9",
    "L-joshi-abc-cut-22aca58b4b8b6f8260a2f4ca",
    "L-joshi-abc-cut-238fd016fcb38e3a6fd1c9d2",
    "L-joshi-abc-cut-241780a29f83aaac4260f079",
    "L-joshi-abc-cut-2bd856333e81c62de486ecbc",
    "L-joshi-abc-cut-3020e22b6d90429dccad4031",
    "L-joshi-abc-cut-30ca6e419a33731c37190cdc",
    "L-joshi-abc-cut-330c171852d4fd872d856d81",
    "L-joshi-abc-cut-340e6130845035bb6e46e7c8",
    "L-joshi-abc-cut-3abfb54d1fb93f68beb5a9e9",
    "L-joshi-abc-cut-3d8d3d4fe15a63af0c68879d",
    "L-joshi-abc-cut-44efd205e8e8e9f4c4744bdb",
    "L-joshi-abc-cut-49faa55bf80534a895fb994b",
    "L-joshi-abc-cut-5085d0bdd92e092fc1b4ec87",
    "L-joshi-abc-cut-5405e30311923b578b80ddd2",
    "L-joshi-abc-cut-604568be0b93331b41141a24",
    "L-joshi-abc-cut-6096fcb20714bbb41d968d21",
    "L-joshi-abc-cut-6bedc25d7f46e072fa123415",
    "L-joshi-abc-cut-6e800d9b739c38560307e490",
    "L-joshi-abc-cut-6fe43c54f9d36ad674e6a517",
    "L-joshi-abc-cut-769c835ba6fae4b61eef6424",
    "L-joshi-abc-cut-771ba4f46a289f58e1830f29",
    "L-joshi-abc-cut-7809182994e9993747444a37",
    "L-joshi-abc-cut-7ccf0b0725b7e127ef34f6f1",
    "L-joshi-abc-cut-7fb11455e7f7e6876da2d0b5",
    "L-joshi-abc-cut-8276d91cf4975adb111708a7",
    "L-joshi-abc-cut-875718dd8472cab4909da73e",
    "L-joshi-abc-cut-8789e3aa32a1551f7735bb05",
    "L-joshi-abc-cut-889c9f028f662981f9fb3e94",
    "L-joshi-abc-cut-8a08f178596e1aa0b030d971",
    "L-joshi-abc-cut-8fdefced32d9779a19668beb",
    "L-joshi-abc-cut-925c3f99df009e7b9562a60e",
    "L-joshi-abc-cut-9a656cc17c3a54eee1b61b34",
    "L-joshi-abc-cut-9d07e82f5e239f6a53495893",
    "L-joshi-abc-cut-9d5994a6bc69e66dd642f887",
    "L-joshi-abc-cut-a143922cc39ea5a3e68f559d",
    "L-joshi-abc-cut-a76d672be34e5a32d886cd7d",
    "L-joshi-abc-cut-a957e558981f69e61a6181d7",
    "L-joshi-abc-cut-aaaedde0f185e690627b803f",
    "L-joshi-abc-cut-adee74b18f025ea394784643",
    "L-joshi-abc-cut-af135e86506dd48c16a24539",
    "L-joshi-abc-cut-b2bc176750c84efa9ff32d3c",
    "L-joshi-abc-cut-bb2aa50f020089d27e7b4241",
    "L-joshi-abc-cut-bb5cc6955719ced50a17b454",
    "L-joshi-abc-cut-bcf388ee0c915ed05bfd66fb",
    "L-joshi-abc-cut-be2be5589f66e55794ccf82e",
    "L-joshi-abc-cut-beb7c34802c2546292b66485",
    "L-joshi-abc-cut-c584c0ea2218871f68e6d898",
    "L-joshi-abc-cut-c932dbb6abcfe12c2f1db8e6",
    "L-joshi-abc-cut-c9781d1809f860fa769772cb",
    "L-joshi-abc-cut-c9a2c8a43d1f184cb8c6b8db",
    "L-joshi-abc-cut-d36b4834f1dc79f82e95eaed",
    "L-joshi-abc-cut-d7a37e9f56bc73855d817322",
    "L-joshi-abc-cut-da3d92c1ae14490e78fba400",
    "L-joshi-abc-cut-db582fd89aac09fc03a0cc3e",
    "L-joshi-abc-cut-deac2bcc2915eaef11b15360",
    "L-joshi-abc-cut-e4833dd4f76f721db80c361a",
    "L-joshi-abc-cut-e91f4e1792eeb07d827f4ddc",
    "L-joshi-abc-cut-eab1196975131c28d44971b3",
    "L-joshi-abc-cut-f049279414c9cb5bffb443a4",
})
CUT_CLAIMS_EXPLICIT = frozenset({
    "L-joshi-abc-cut-1c13cb89bb71afebf7e2d448",
    "L-joshi-abc-cut-1ee90a51fc18cb9f5c92b41a",
    "L-joshi-abc-cut-53a9700fed425748e86d8e29",
    "L-joshi-abc-cut-87890c34baaed310ce2ec1ae",
    "L-joshi-abc-cut-a3cd0d3baca0a0da13b5369d",
    "L-joshi-abc-cut-c2d73cbc39b95b209f6519d4",
    "L-joshi-abc-cut-d0bff8fa2edbe45f9123e0ae",
    "L-joshi-abc-cut-f8216742adb0811e8bde7419",
})


# Twin-prime cut IDs reviewed on 2026-11-30. Verified refutations use the lease ledger.
TWIN_PRIME_CUT_CLAIMS_CLOSED = frozenset({
    "L-twin-primes-cut-029dc6c701f6202cc93d64bc",
    "L-twin-primes-cut-03e91720abde4cbd18afb59d",
    "L-twin-primes-cut-082c3fd5d3c1653f53361b47",
    "L-twin-primes-cut-0ac19a29b59357ccca6b39a9",
    "L-twin-primes-cut-0db1316bfc5bd95d8e6ea19d",
    "L-twin-primes-cut-1301d59a2338d845e7539b4f",
    "L-twin-primes-cut-17b54f94162a053bfed54f96",
    "L-twin-primes-cut-2b5a8c39956bd7392fecdf97",
    "L-twin-primes-cut-32ca7cf14122961f17ddcc2c",
    "L-twin-primes-cut-354576e93b5236036019b93d",
    "L-twin-primes-cut-3a842ed87750a79c502724ed",
    "L-twin-primes-cut-4063accfc766c0ba8313da20",
    "L-twin-primes-cut-4781decae42fc1bb3d8a1347",
    "L-twin-primes-cut-479593ccd0bc3c6220f38bf8",
    "L-twin-primes-cut-490742402118018b9e1263c4",
    "L-twin-primes-cut-4a881f58d04032da6e615119",
    "L-twin-primes-cut-533a836737983dd3a3f13944",
    "L-twin-primes-cut-5822ea69d13f4e788663f848",
    "L-twin-primes-cut-5b97f5cb6a779574aff79a0d",
    "L-twin-primes-cut-5c5792a29777c38bb6cb6312",
    "L-twin-primes-cut-5f2dc39f2f9b3fcf3ca8223c",
    "L-twin-primes-cut-6dd78dd34f5b47932c6f95e8",
    "L-twin-primes-cut-6f59ff9d4cc40e3684142534",
    "L-twin-primes-cut-7125c6531b4d364492991c27",
    "L-twin-primes-cut-726d6ddd6d89b7dced2f331e",
    "L-twin-primes-cut-783605e9a69454bea51bd14d",
    "L-twin-primes-cut-7be44c68a133958f2679816c",
    "L-twin-primes-cut-7bf17ea9d111457e15273ea5",
    "L-twin-primes-cut-7cea2ea625643c0fbab91df7",
    "L-twin-primes-cut-7df6488493d0cbde5cd8f7d8",
    "L-twin-primes-cut-8f988f864aba235b65311837",
    "L-twin-primes-cut-9b7b0df0b283f626411c346a",
    "L-twin-primes-cut-9c9db9c2630a4c5cfe91d0a4",
    "L-twin-primes-cut-a089fe838304757829129362",
    "L-twin-primes-cut-a30dd9f4e458bcb344cc867c",
    "L-twin-primes-cut-a699accda629cb2ad4cb8c42",
    "L-twin-primes-cut-a902f1ab4cf028bbda164aaa",
    "L-twin-primes-cut-a96389a36c2089912ecb0d4a",
    "L-twin-primes-cut-ac088432ed2e1081fb555fa5",
    "L-twin-primes-cut-ad34825ee8aed303a7339e2d",
    "L-twin-primes-cut-ba7e312e469cd7df49728a03",
    "L-twin-primes-cut-bcd60bdfd03f9447ea5be6ee",
    "L-twin-primes-cut-bee021ebe889b4e86d33bd75",
    "L-twin-primes-cut-c28283b50da35ad955b86276",
    "L-twin-primes-cut-c4d970ad7e3b3e3682eb6127",
    "L-twin-primes-cut-c4f900e803b1ac4face86c85",
    "L-twin-primes-cut-ca49beb934da90f56c9fbdbc",
    "L-twin-primes-cut-ca7069c2d15a8469ca14dd11",
    "L-twin-primes-cut-ccb5f428e47d60f09711f5ce",
    "L-twin-primes-cut-d1c8bdcbbc23318d2fa140a6",
    "L-twin-primes-cut-d4d6b97fff3c03f212875fd6",
    "L-twin-primes-cut-d504bad253604ae5722abd38",
    "L-twin-primes-cut-d62442813665a200ab833730",
    "L-twin-primes-cut-ddab647a7e2aa9860a513fa1",
    "L-twin-primes-cut-e9c2ec4ffccbf0815ac96f25",
    "L-twin-primes-cut-eab152a8e7bb4b1e20729adb",
    "L-twin-primes-cut-eba5f837e6410094a92ad1bd",
    "L-twin-primes-cut-ec0fcc8e596b82a953459c43",
    "L-twin-primes-cut-ee49891a8c82ba48c17ab308",
    "L-twin-primes-cut-eedddc81d2d4dd82433344e1",
    "L-twin-primes-cut-f3a8b1d518207677f28758c3",
    "L-twin-primes-cut-f499154bfd96a23e21965c56",
    "L-twin-primes-cut-fef8f2b2d5faa98f1c4da89b",
    "L-twin-primes-cut-ff1a560653b66e80da5ba4f4",
})
TWIN_PRIME_CUT_CLAIMS_EXPLICIT = frozenset({
    "L-twin-primes-cut-3567d85768c92b3b8658392f",
    "L-twin-primes-cut-37f3e636d2e8eeb1ebf7d2d4",
    "L-twin-primes-cut-3d694079f6ca95a5f8df60d0",
})
# Reopened under CI v4 (128 GiB zram ceiling + 90m/270m budgets); kept as an empty set for compatibility.
FAILING_CUT_CLAIMS_CLOSED = frozenset()
# Cut tasks closed on 2026-12-05 because no cut task in their family (same route parent)
# has been proved since 2026-12-02 00:00 +08:00.
STALLED_CUT_CLAIMS_CLOSED = frozenset({
    "L-goldbach-cut-000622f7d10923c60eb4ad6a",
    "L-goldbach-cut-008ad20d4c39e8816793e4fb",
    "L-goldbach-cut-008da8e84cc39632e0dd14af",
    "L-goldbach-cut-00bc78253274b8b844a9cc86",
    "L-goldbach-cut-00dec04d77523965cf3f49b3",
    "L-goldbach-cut-00ebf375a1d219b8ba976e18",
    "L-goldbach-cut-0101d5ad04bd8322d98f0dff",
    "L-goldbach-cut-01942d2a55cdbc37092d6ac4",
    "L-goldbach-cut-01b2ac565a11c1bf7ac391e4",
    "L-goldbach-cut-023dc8a04ab14a91cdcb1776",
    "L-goldbach-cut-02aab4ac77906f1936d14042",
    "L-goldbach-cut-02cd8119acd730e2c440bf02",
    "L-goldbach-cut-033885e5cd421be191213ec7",
    "L-goldbach-cut-033adc55bf95ef1ce7133285",
    "L-goldbach-cut-0402fef7887046492dbe9c3c",
    "L-goldbach-cut-041093ec8934440ea7430b8e",
    "L-goldbach-cut-0413286b9e8b029292836727",
    "L-goldbach-cut-0433b1bd403dfca28b163a14",
    "L-goldbach-cut-04642b12903a2736a0f182f9",
    "L-goldbach-cut-056279e4f73a2786f3335546",
    "L-goldbach-cut-05b3f6d34a1ddc7c738ba746",
    "L-goldbach-cut-05bda1690eb46f6f4c39f615",
    "L-goldbach-cut-05f926bcb1e9e23cc1ef9e1d",
    "L-goldbach-cut-06b70cb961b56615eafad36b",
    "L-goldbach-cut-073c33896df9cbcd8c0d2ec1",
    "L-goldbach-cut-077956e37329beac7e64ae49",
    "L-goldbach-cut-07e285bf8aaf5dfcc1775d8b",
    "L-goldbach-cut-08063777887f268f334f94c7",
    "L-goldbach-cut-08344cae38591af5d6ce3a96",
    "L-goldbach-cut-088292b427ce8e51201cb625",
    "L-goldbach-cut-09812fc158dca46835319e50",
    "L-goldbach-cut-0985a54b8ef8a3f5c27a5b0e",
    "L-goldbach-cut-09d6fb92b5c26e3af402af1c",
    "L-goldbach-cut-0abe2f66ae5cfc4c9ae3e57e",
    "L-goldbach-cut-0ad5a18435e0ebaf3f939c32",
    "L-goldbach-cut-0b24030c66e5ac8d8507eca1",
    "L-goldbach-cut-0b83f2bc272df5d4161180a3",
    "L-goldbach-cut-0b87ebedfa63e360be39db47",
    "L-goldbach-cut-0b8fc3bf47639604708e718f",
    "L-goldbach-cut-0bcdba874af5d18083535dda",
    "L-goldbach-cut-0bdcd065800cee0e166d2490",
    "L-goldbach-cut-0c1e7654fb0f02318c37df62",
    "L-goldbach-cut-0c7c576ff848551d1bf84f5a",
    "L-goldbach-cut-0c8eb4310de7346ff5a0dd5e",
    "L-goldbach-cut-0d5a57782fb275866cff3678",
    "L-goldbach-cut-0de210b20c99fbf231d2989e",
    "L-goldbach-cut-0dfba8279e8212c2a27157c1",
    "L-goldbach-cut-0e3188b4178e3ab5f5cb9b9e",
    "L-goldbach-cut-0e384f3bbcfa8e778558293f",
    "L-goldbach-cut-0f0d2f0f4523c3c746671cc5",
    "L-goldbach-cut-0f17fbe8fbeed7d7c45b05c1",
    "L-goldbach-cut-0f4418f3b1a1351656288f53",
    "L-goldbach-cut-0ff9cb93cd6b93dc7d28fd5c",
    "L-goldbach-cut-109b544ec4f00fec39df3435",
    "L-goldbach-cut-10b256d6380f10199ff91240",
    "L-goldbach-cut-10ea837797753a7787eb3ddc",
    "L-goldbach-cut-110f8ec1eedb468a4b32f7d1",
    "L-goldbach-cut-112b5fd2e28640c297528e54",
    "L-goldbach-cut-11a9f43dfdc210065ed143cf",
    "L-goldbach-cut-11aa66b58ba95cc4cba5d9fa",
    "L-goldbach-cut-11eb996a7363206a0588d938",
    "L-goldbach-cut-11f3b4bade9cc618f9eb7cd4",
    "L-goldbach-cut-122556f8f996d8868d45fe33",
    "L-goldbach-cut-12a4466b7af3140e43be3413",
    "L-goldbach-cut-12d3c02167c2602dbf388c6e",
    "L-goldbach-cut-131f3e381f0f0411ab9feb56",
    "L-goldbach-cut-1349a7c0868e848a26b38a9b",
    "L-goldbach-cut-1360f41c3e4915140a2214f1",
    "L-goldbach-cut-13b3d3b4b95ca79b453fa5b1",
    "L-goldbach-cut-13db05aeb05e17536f4631c0",
    "L-goldbach-cut-143692a735bfa610dec5254e",
    "L-goldbach-cut-146df0e8a4a6d892f34d6ed5",
    "L-goldbach-cut-148636cab4296510a97f5a42",
    "L-goldbach-cut-1526562ee98d15c5e5a9e9d2",
    "L-goldbach-cut-15aca350dd6927857b709c4b",
    "L-goldbach-cut-15ec6f95212970625efd9eac",
    "L-goldbach-cut-16a175ba4f0eaf2aabd6cf45",
    "L-goldbach-cut-16cba8008ee4c0d91000e047",
    "L-goldbach-cut-17181e8c8b04678882b5a046",
    "L-goldbach-cut-17b79fdbe42e257aa44251f5",
    "L-goldbach-cut-17c761e18e79f6d930e43c05",
    "L-goldbach-cut-17d45da824584481b71077bd",
    "L-goldbach-cut-182dea50451efc4af4105fb9",
    "L-goldbach-cut-18c43de3a43ddabe65fec5bf",
    "L-goldbach-cut-18e20f2d20915c7e83320043",
    "L-goldbach-cut-18e2796d5b1f02703e2a8091",
    "L-goldbach-cut-18e595703c6ba676d53cdc5f",
    "L-goldbach-cut-18f47ff6e8b7b86df372f6bd",
    "L-goldbach-cut-19193a6567225f497b2c29bd",
    "L-goldbach-cut-192406f4b7bab180ea134527",
    "L-goldbach-cut-1950b22ced1402a34e435e9e",
    "L-goldbach-cut-195bcaa1f54089794efa3a70",
    "L-goldbach-cut-1a4f0528ab7da705f3aa3906",
    "L-goldbach-cut-1a5a5cc4866aadf7924213de",
    "L-goldbach-cut-1a9440c032dad8895d89bc0e",
    "L-goldbach-cut-1b3436f019d83e4616916c27",
    "L-goldbach-cut-1b6c6edffd3d1aba902fcbe7",
    "L-goldbach-cut-1b7711c387ddeae27ed90d18",
    "L-goldbach-cut-1b8a135c5393594a8e2a54c0",
    "L-goldbach-cut-1bb7e8435b68257f2fe7182e",
    "L-goldbach-cut-1bce9c1295e389dab44527d3",
    "L-goldbach-cut-1bd504c9e61251cadfe5a96f",
    "L-goldbach-cut-1be21573047498a6eef2f23f",
    "L-goldbach-cut-1c8b5e305598ce5c7d3de01b",
    "L-goldbach-cut-1d49ccaa7cef9ae610bed975",
    "L-goldbach-cut-1e05ee16f5cfdc2abf090622",
    "L-goldbach-cut-1e57c8953638ca4c65e526ac",
    "L-goldbach-cut-1eeb452c43633f6877d61bd7",
    "L-goldbach-cut-1f7e2a1b7d8b31f2a6a70542",
    "L-goldbach-cut-1fc503211d9dda7b2f61e267",
    "L-goldbach-cut-1feea065bcff1c10dbf66986",
    "L-goldbach-cut-216b4b898a372a9b7a9671ef",
    "L-goldbach-cut-2177a9ef51a1685fea5b7983",
    "L-goldbach-cut-21b51220780eea057e8e46f2",
    "L-goldbach-cut-22b288d4e25fffdd500be451",
    "L-goldbach-cut-22ed19e2946c10a83715eddb",
    "L-goldbach-cut-22f1e5d4b3cb7b6c705bd772",
    "L-goldbach-cut-23157218ff5f8d2cf56873fc",
    "L-goldbach-cut-23a1ae39c51825707f0b90cf",
    "L-goldbach-cut-23d037356f86b452f28e2e42",
    "L-goldbach-cut-2401abb765b5d41068e4fa96",
    "L-goldbach-cut-248194d4c36d62c3292a3fab",
    "L-goldbach-cut-24a87d87cfb93f86aaa3a3c5",
    "L-goldbach-cut-24c1502b8b1369c263f938b0",
    "L-goldbach-cut-251be5ceaa70e6f8cfd7b3e9",
    "L-goldbach-cut-25227af4b08d825909a14616",
    "L-goldbach-cut-25237e74a55328cbc8cb593f",
    "L-goldbach-cut-253ebea30a38e47ea036bc3e",
    "L-goldbach-cut-25fdf1cc2597522008bace5c",
    "L-goldbach-cut-264b3049e8c18745630a0681",
    "L-goldbach-cut-27042d7be546e4a21ae1954c",
    "L-goldbach-cut-270469c5755e6dfa19ab99c8",
    "L-goldbach-cut-271ec017bb603bc810365a10",
    "L-goldbach-cut-2761af16f83c234a8d122b94",
    "L-goldbach-cut-27f36c4f22df049dac753b0b",
    "L-goldbach-cut-2849aa4dee3ad31925618bd9",
    "L-goldbach-cut-286cff235156ee4a7deeaa2c",
    "L-goldbach-cut-287bc1e5990c9ff96f88101b",
    "L-goldbach-cut-2896706c2faee6b6b70fc30d",
    "L-goldbach-cut-28b73832ec508c44ba7be12b",
    "L-goldbach-cut-29556d74ae11d1985566fdc8",
    "L-goldbach-cut-29eef1db5fbd281a0f1a843c",
    "L-goldbach-cut-2a16e958244656dc1caab04d",
    "L-goldbach-cut-2a1b4703629966342c06922c",
    "L-goldbach-cut-2a53a58ba9e0bd9efbc34bc7",
    "L-goldbach-cut-2a58334c15236041ecaedf8b",
    "L-goldbach-cut-2afa0b9382d6c1a4e913e9ed",
    "L-goldbach-cut-2b1d8a3e77ce6f8193c23095",
    "L-goldbach-cut-2b3aaa7fefe7bb0145d87177",
    "L-goldbach-cut-2bd15430729e9a2871658f33",
    "L-goldbach-cut-2be3cf85fa560999dc880e00",
    "L-goldbach-cut-2c82f5c483d997037b110c58",
    "L-goldbach-cut-2c8fb421fb8310d54f38e898",
    "L-goldbach-cut-2c9b03df984d9012afda8f0d",
    "L-goldbach-cut-2da7bd4977982962d08bed32",
    "L-goldbach-cut-2df648666365b75fc72794de",
    "L-goldbach-cut-2dfccb3db4c7921d4e294589",
    "L-goldbach-cut-2e0600989fd70a19a80ea6f8",
    "L-goldbach-cut-2e2260f6709829cb3b5b3845",
    "L-goldbach-cut-2ed018b22ab96f5d2ce2195c",
    "L-goldbach-cut-2f067999ceec29261d376f77",
    "L-goldbach-cut-2f128e9641d9afee71cc10da",
    "L-goldbach-cut-2f12f42eb3492649260d27c9",
    "L-goldbach-cut-2f251f7e77e773215471de55",
    "L-goldbach-cut-2f402ff23dc64550ab2f25a7",
    "L-goldbach-cut-3004cc7f660effb7ab6572ac",
    "L-goldbach-cut-3040b5eb4496a07aec2dea42",
    "L-goldbach-cut-30afb4b4e2999f871e96f46f",
    "L-goldbach-cut-3167f7255ddb1f48586bf9f5",
    "L-goldbach-cut-318070940db26a1fa1bb5d48",
    "L-goldbach-cut-31859da965d329992f3b577e",
    "L-goldbach-cut-31b075f4e82d73510ae53b94",
    "L-goldbach-cut-32090e36842f509a5c24a32f",
    "L-goldbach-cut-320dba64af591edcec532b12",
    "L-goldbach-cut-32d611d0120d7d3aeb2d4991",
    "L-goldbach-cut-33968aab8b665e5361626b9d",
    "L-goldbach-cut-3411fa448630d0c8dacb1773",
    "L-goldbach-cut-3417d6ef5826135d54e9f53a",
    "L-goldbach-cut-3472aa6911c3c8220f87f3de",
    "L-goldbach-cut-352b295cf9edcdbb6f04c895",
    "L-goldbach-cut-35483224af6e81ec18ba5385",
    "L-goldbach-cut-355cea46bdf0a70be573260f",
    "L-goldbach-cut-359bb4ca1af5cfe79428f711",
    "L-goldbach-cut-35a4a878beffaa0ef8c33956",
    "L-goldbach-cut-35bcf367b07b88c3931bb6f4",
    "L-goldbach-cut-35ce59da1cb16702e342460d",
    "L-goldbach-cut-35d05a47eb26f61a1d223d68",
    "L-goldbach-cut-35dd9b9d87d539042e203eb4",
    "L-goldbach-cut-36073b5f2b063f3129d02826",
    "L-goldbach-cut-3646dad1a91d4eaf8cc07379",
    "L-goldbach-cut-365fbaf6e6bd346af75a4945",
    "L-goldbach-cut-3668d24b82fecb1e82c39cd4",
    "L-goldbach-cut-36b957809c90ab73bc92b1a0",
    "L-goldbach-cut-36faa11ad302801cdcc9b0c9",
    "L-goldbach-cut-37154c01ac66e71f8ae91ef2",
    "L-goldbach-cut-3825f0f0ed725c8791de083b",
    "L-goldbach-cut-384617b9b3f09863c358a6c7",
    "L-goldbach-cut-387de8c368f86cf059140678",
    "L-goldbach-cut-38b794215f0a23525ceabcc8",
    "L-goldbach-cut-38c428003e894a9c0c200b44",
    "L-goldbach-cut-38f18a53df46c47e0eb4ef79",
    "L-goldbach-cut-3966b605fc7764281ed8e287",
    "L-goldbach-cut-396efec22160e2071837e2fc",
    "L-goldbach-cut-39a7c9bfd1028e263cc3e532",
    "L-goldbach-cut-39ad58262804071a1bed84a3",
    "L-goldbach-cut-39ed11f55ca954f1bb1e72b3",
    "L-goldbach-cut-3a4a5366552860900fe272a1",
    "L-goldbach-cut-3a71f09ed88dd0ab9fe78fe1",
    "L-goldbach-cut-3a77d17524277fc98ccf1d96",
    "L-goldbach-cut-3aec08a6b4a84fa39edeaee5",
    "L-goldbach-cut-3afc4d35d7c70aa383c4ad53",
    "L-goldbach-cut-3b234a66e4e0b06a599d42b7",
    "L-goldbach-cut-3b328ce00fe74dc728f17d63",
    "L-goldbach-cut-3bde1aa7e93ed829c1b7d486",
    "L-goldbach-cut-3bdf25a10eed5a7d0644045d",
    "L-goldbach-cut-3be71a113399988b27353280",
    "L-goldbach-cut-3c23ad5a44747fd194943527",
    "L-goldbach-cut-3c8567a048a0784f50d520a9",
    "L-goldbach-cut-3ccf213b48af2878637b3690",
    "L-goldbach-cut-3d23a626e72d6dbbbb5f614f",
    "L-goldbach-cut-3d3cc56932e2fad48139c9cc",
    "L-goldbach-cut-3d6f850c9874ab61ed1a3705",
    "L-goldbach-cut-3db45b50d0af6990b21a80ef",
    "L-goldbach-cut-3e18317a3892185955cc9cef",
    "L-goldbach-cut-3e3d138ed5333e89de49183e",
    "L-goldbach-cut-3e9aa83b8fd819be2708f9f6",
    "L-goldbach-cut-3ece3e10921d19d17ba06755",
    "L-goldbach-cut-3f0496c7e7c163c096bdc535",
    "L-goldbach-cut-3f0c4d11ef4890f18736b639",
    "L-goldbach-cut-3f153d6d2ee00a2de9073927",
    "L-goldbach-cut-3f2f51561f57b67b2ab12b17",
    "L-goldbach-cut-3fa8c592feaa3a040b699e60",
    "L-goldbach-cut-3fbc766ff312f1372da2e782",
    "L-goldbach-cut-40061234ba27bb22b486d081",
    "L-goldbach-cut-4094335db2babeed7cd0ca1e",
    "L-goldbach-cut-40c3028e42775952983f6668",
    "L-goldbach-cut-40d99a48fcac91f97e1ad6e0",
    "L-goldbach-cut-410d327cd15be0163639520f",
    "L-goldbach-cut-4145a244a00f4619dd992c45",
    "L-goldbach-cut-41abc43041f207f79fe32397",
    "L-goldbach-cut-4379276139ff6eb74dfd05fc",
    "L-goldbach-cut-43d93d2c0de424af7084c975",
    "L-goldbach-cut-445c552a754032130ccae1bb",
    "L-goldbach-cut-446b12aa26af7a6b2d8d73a5",
    "L-goldbach-cut-446e375b6725543eae923059",
    "L-goldbach-cut-4472257c0bbb14527effcefc",
    "L-goldbach-cut-447e0a57a152abe951849d7c",
    "L-goldbach-cut-448dd335010dc8410f0ab4da",
    "L-goldbach-cut-4507172435f876aa0613c595",
    "L-goldbach-cut-452aeac690752bca491c86e9",
    "L-goldbach-cut-45a1f08edbd61494f5167215",
    "L-goldbach-cut-45f2ab41eff0d822fceb4d7b",
    "L-goldbach-cut-46252a8123dedd6190c1fed4",
    "L-goldbach-cut-463d7d3640b3118f7baab926",
    "L-goldbach-cut-4664724ecfc9e95035defa0e",
    "L-goldbach-cut-473131ab41c7eebffd77b641",
    "L-goldbach-cut-474cb6da608c4447edb68643",
    "L-goldbach-cut-47bbf76622f83f5a77fce608",
    "L-goldbach-cut-47d4a8dee02c79183f5eabce",
    "L-goldbach-cut-47f772ce078ce44db344b2fe",
    "L-goldbach-cut-480343520f85fdb7ea16c578",
    "L-goldbach-cut-4858e8e683e067f3f4144ae4",
    "L-goldbach-cut-4884ab4a0ee99099642d4c8d",
    "L-goldbach-cut-48cfb5ad58c48e339f261a0e",
    "L-goldbach-cut-49222182386d39ef8dc6a06f",
    "L-goldbach-cut-4932edd908fc888293d70d53",
    "L-goldbach-cut-496645848866a7eb289ed16c",
    "L-goldbach-cut-497ca8c8b8c97af57983f084",
    "L-goldbach-cut-49fd89d1bab7eb48c2ff1ddb",
    "L-goldbach-cut-4a2e87324be1f7cf48fe5737",
    "L-goldbach-cut-4a4e36f7301bc22117e3783f",
    "L-goldbach-cut-4ad95084449357bfbc5da42c",
    "L-goldbach-cut-4adc7973084458e1d3bf99cc",
    "L-goldbach-cut-4b16cefec6b92d7c80fcc25a",
    "L-goldbach-cut-4b64f4c8ac255a510aef47f3",
    "L-goldbach-cut-4b747af91cdb3631d7271685",
    "L-goldbach-cut-4b8929eb85d42486a34efa46",
    "L-goldbach-cut-4b8ea2e4456281d1a5d354a8",
    "L-goldbach-cut-4ba52d9915a19db1ac011366",
    "L-goldbach-cut-4c0b2a791d8064029ecc35c2",
    "L-goldbach-cut-4c61fe5dff45d4985e280ec6",
    "L-goldbach-cut-4ca2432d7da277e448146d10",
    "L-goldbach-cut-4ca790f7a110ece87817dbdf",
    "L-goldbach-cut-4cb85558ad4760847a733d99",
    "L-goldbach-cut-4cd80d5d861f6a465e889b89",
    "L-goldbach-cut-4d06ae77fc9f8616aea077e4",
    "L-goldbach-cut-4d0e57926b4666152aa4ee5d",
    "L-goldbach-cut-4d4b1ea5ca7fc3e8978f4ee3",
    "L-goldbach-cut-4d5bbdb3f87eb3047bb73a46",
    "L-goldbach-cut-4d63a19702e4921661ef4543",
    "L-goldbach-cut-4dd9db52f1ae5e0d84a7773f",
    "L-goldbach-cut-4decb32526afb890692d383d",
    "L-goldbach-cut-4f1477444d5e0789c5e2de55",
    "L-goldbach-cut-4f2432a65a523b33697972b7",
    "L-goldbach-cut-4f6ba66e12e793b333a57ff2",
    "L-goldbach-cut-50a40513c436e24f66c452da",
    "L-goldbach-cut-50afa43026d4de57423f3457",
    "L-goldbach-cut-50c5e9cdd38f280a0898a66f",
    "L-goldbach-cut-51398934dcf76242850edc32",
    "L-goldbach-cut-5155bb69f13305670a4ad0fb",
    "L-goldbach-cut-5165102e58c0c11ef7d94e66",
    "L-goldbach-cut-5187a2cd884a89005d4e0a19",
    "L-goldbach-cut-51eeb0ffeb393e63e129c6b5",
    "L-goldbach-cut-5210be5308d7c1d5fd322705",
    "L-goldbach-cut-5229070759d798b3af37b88a",
    "L-goldbach-cut-524233631c7d227a9627652d",
    "L-goldbach-cut-52a45f6635fa4bbab467b512",
    "L-goldbach-cut-52be30caa355d2c5c3cf8af3",
    "L-goldbach-cut-535d374c20f9a84b5b4f3fbb",
    "L-goldbach-cut-536837bd25527c621a2bef62",
    "L-goldbach-cut-537846ad8751342a8dcae98d",
    "L-goldbach-cut-53b64e0bcdd99f854c5a6f6e",
    "L-goldbach-cut-54125c1a9d17f89204b68c5e",
    "L-goldbach-cut-5428934cc46d31723d80ec83",
    "L-goldbach-cut-546f72845d950eebca16af53",
    "L-goldbach-cut-54c7556599eae0fbe19ef2c0",
    "L-goldbach-cut-5601652dc941347701e20e9d",
    "L-goldbach-cut-5669129cf74b24af5bbb03d2",
    "L-goldbach-cut-567529a09a6b61dbb8f3643e",
    "L-goldbach-cut-56aa331fe914ad8386a38faa",
    "L-goldbach-cut-56d0ab61ccd5b0fa2ddef0d1",
    "L-goldbach-cut-56fe4d3c93ba2d0b10e28a6b",
    "L-goldbach-cut-570f5e7be1135fd81a8a3336",
    "L-goldbach-cut-57342c13ecd6aaf9c43df743",
    "L-goldbach-cut-57ce53e7f8878f48153b468b",
    "L-goldbach-cut-5849cb4f8bb999baaae4abf3",
    "L-goldbach-cut-586f88a31fda3e961e000440",
    "L-goldbach-cut-58f4662b4705462cd6da6211",
    "L-goldbach-cut-594bf94868eca25f39528d69",
    "L-goldbach-cut-594e093c23c2b1a7fff4fc16",
    "L-goldbach-cut-598fb96fc5c6a885fcb810bb",
    "L-goldbach-cut-5ac3417ecdaa0c4bd590ff83",
    "L-goldbach-cut-5ac9409ef887eef477b2a990",
    "L-goldbach-cut-5b1080c4c1c0b1cdb728ea78",
    "L-goldbach-cut-5b2ad03634b34f437fdf550f",
    "L-goldbach-cut-5b31165ddb202c44682a5942",
    "L-goldbach-cut-5b88371bafb71c83e4030c3e",
    "L-goldbach-cut-5b923299da8408ed9d9fffe7",
    "L-goldbach-cut-5ba8e7d4411b8feadbab7ff0",
    "L-goldbach-cut-5c1ada8d2dfd84e562020a68",
    "L-goldbach-cut-5c2f520d68e2f6560d3297dd",
    "L-goldbach-cut-5c3ff4bc55792cbba5684975",
    "L-goldbach-cut-5c78f3f2d7edd0d1e06ac99b",
    "L-goldbach-cut-5cb4c19c24e94103ef0a8f34",
    "L-goldbach-cut-5cc021679356f45c4050e429",
    "L-goldbach-cut-5cd72398ad3afe732d32edba",
    "L-goldbach-cut-5ce05f31975318305a6ac258",
    "L-goldbach-cut-5ce7d6e8dca20bc66a267462",
    "L-goldbach-cut-5d0e4188c5b26b85ee275b53",
    "L-goldbach-cut-5d52004190d92bca93be121a",
    "L-goldbach-cut-5d561f4a599dcb3d82fec57a",
    "L-goldbach-cut-5d7f06e0f956869b5150d5cd",
    "L-goldbach-cut-5da6bbecb8909429b8c797c3",
    "L-goldbach-cut-5dc8a0e9491894c74cf42849",
    "L-goldbach-cut-5dd98d79fcdff2058340bbe5",
    "L-goldbach-cut-5e249c393a88e877e5ed885e",
    "L-goldbach-cut-5e5a1b94db8b4cb035c467fd",
    "L-goldbach-cut-5e9f8a8dd0dc91001a5656ec",
    "L-goldbach-cut-5eb70d35d0d67d8ffb2800d9",
    "L-goldbach-cut-5f86190609bf32232d64c9a8",
    "L-goldbach-cut-5fc17fbb5f2972f384a20571",
    "L-goldbach-cut-5fd6436c5bc2b34b79cc80cc",
    "L-goldbach-cut-603c9974b7ca5f6d53dae6f0",
    "L-goldbach-cut-6082d8b264b7d3fe321cc883",
    "L-goldbach-cut-60c29a678fd67a9008766c75",
    "L-goldbach-cut-60cea86a59edbad52400c047",
    "L-goldbach-cut-61d9afdecea7af79e412160a",
    "L-goldbach-cut-62333f707eb31a1081077a25",
    "L-goldbach-cut-6233a0d22567b49de206b862",
    "L-goldbach-cut-623eb52cdf1bd37a88d7d4b7",
    "L-goldbach-cut-62740379397a41f2b0458125",
    "L-goldbach-cut-62b1e40368efaa6c32e172a5",
    "L-goldbach-cut-62d0f8d387ee053b74b7e8c4",
    "L-goldbach-cut-630f3d7105fcc77342e32b40",
    "L-goldbach-cut-6390e23aa5643b1ee0467b9a",
    "L-goldbach-cut-639c76531a2efc7245017b6c",
    "L-goldbach-cut-63daabae123d51b284d2d8e1",
    "L-goldbach-cut-65131a75511afaff3d2a2e32",
    "L-goldbach-cut-656876ab063be3f18e2749e4",
    "L-goldbach-cut-657b2c9ed8353c9e3bdd4b87",
    "L-goldbach-cut-667e6a56fecf5461fbfd3e70",
    "L-goldbach-cut-672eb440e4e3d57856483af9",
    "L-goldbach-cut-67c7296f464e20bb44328237",
    "L-goldbach-cut-680ba7b64062d3da6211ae37",
    "L-goldbach-cut-688449931307bb674ac649ab",
    "L-goldbach-cut-699d21423f2e69ec96855401",
    "L-goldbach-cut-69bc74a4e5072d5d31c18812",
    "L-goldbach-cut-6a69a591a70543aba2fd6a0e",
    "L-goldbach-cut-6aca426eea862a017768cc63",
    "L-goldbach-cut-6aff3078131fa5bf07fe800c",
    "L-goldbach-cut-6b414565f7ec583a3569bbb8",
    "L-goldbach-cut-6be8a99149fd0c495ec2ddc1",
    "L-goldbach-cut-6cc768c774ad5ccecf8608ec",
    "L-goldbach-cut-6ccc2f3669eee25340732962",
    "L-goldbach-cut-6ce6802139a1ab466bf948e6",
    "L-goldbach-cut-6d144aee7efb40f09b48b213",
    "L-goldbach-cut-6d4cac5dc2204777d92a5307",
    "L-goldbach-cut-6d5aa254cb1b84ecc9cf48aa",
    "L-goldbach-cut-6d7a816c28b908f860766b7b",
    "L-goldbach-cut-6daa12d83c2737cc97cd0a38",
    "L-goldbach-cut-6dafc22d640b1261d5451158",
    "L-goldbach-cut-6dc132d919d50426d5825acc",
    "L-goldbach-cut-6e19167a14dd121b82e53b0f",
    "L-goldbach-cut-6e65d420c1e68e9dd463fe4e",
    "L-goldbach-cut-6e948d2fb49ee78745841e6d",
    "L-goldbach-cut-6ea36e95c9fb53fc7fef00a4",
    "L-goldbach-cut-6f432d963e23dbb22037e045",
    "L-goldbach-cut-703b7a2d222830f9231cb0ac",
    "L-goldbach-cut-705d8d8d633b0155e47f2392",
    "L-goldbach-cut-706b5731144bf6f030311b38",
    "L-goldbach-cut-707f338189c03ef34cea0b1b",
    "L-goldbach-cut-70ad4bb0ba5d935d28a8b871",
    "L-goldbach-cut-70b96866075f1791e5cd1499",
    "L-goldbach-cut-70cbc2169ce3979d90a0dc0d",
    "L-goldbach-cut-7122434e3bce94a0c7ec085d",
    "L-goldbach-cut-71569282ffd366307538181c",
    "L-goldbach-cut-722ab0786297ac8fa4092766",
    "L-goldbach-cut-72857c09a80dc13f80f19f51",
    "L-goldbach-cut-72ee823cfe2a2e4bf6664048",
    "L-goldbach-cut-73801ada8ad2deaa77516515",
    "L-goldbach-cut-7480865088edd7b995ab2f05",
    "L-goldbach-cut-74cce65ff2c379c937e8bb50",
    "L-goldbach-cut-75073aeec8255aa9da2bd567",
    "L-goldbach-cut-753d3ee4e50b1134e438c3c8",
    "L-goldbach-cut-7554d9c4f274f8eb73d63268",
    "L-goldbach-cut-756d10db76cd43da7f0162e7",
    "L-goldbach-cut-759995ea2af944e177ace407",
    "L-goldbach-cut-75a7a5ba5efc3b910d70d8a8",
    "L-goldbach-cut-75bd9179a99a59004b59487e",
    "L-goldbach-cut-76ae0cf496a4da1a59c37bca",
    "L-goldbach-cut-76cf8a3d7d185dceeacad756",
    "L-goldbach-cut-76ed19b3641ee3ed5ca7bdbe",
    "L-goldbach-cut-776303be4561d9145a5f22d5",
    "L-goldbach-cut-77b7180fe882e101b90c3d51",
    "L-goldbach-cut-77e42a55d69d0bce95ee6c55",
    "L-goldbach-cut-78c0ede1f98bdb9e3b392606",
    "L-goldbach-cut-793d60458a7fc2ddba447acb",
    "L-goldbach-cut-794e4a9595fd69edb85f6b7c",
    "L-goldbach-cut-79a7f66417016c67f2ca8c79",
    "L-goldbach-cut-79b59cc80492c2671af897f0",
    "L-goldbach-cut-79cedf30cb55539008a4312d",
    "L-goldbach-cut-7a29f3410b41a14bb6f83d06",
    "L-goldbach-cut-7a5bed56b543ae675c23add4",
    "L-goldbach-cut-7a690fd9a5ed34537d148603",
    "L-goldbach-cut-7ad1ddb7038655069c8644ac",
    "L-goldbach-cut-7aeffee92f9427994f6c04dd",
    "L-goldbach-cut-7b34a9c2b20ae674da6b29ba",
    "L-goldbach-cut-7bf5d6a4a15fbb32e6ccbab3",
    "L-goldbach-cut-7c10a347ab9f2a189f5c090a",
    "L-goldbach-cut-7c3e45f31346eb82de601873",
    "L-goldbach-cut-7c5686ed315ecc9eea9db24c",
    "L-goldbach-cut-7c6f5c900ef8f3722339db1b",
    "L-goldbach-cut-7d2b010ac950b52dd7b4722a",
    "L-goldbach-cut-7dee3ef443c6e4b9035e78b3",
    "L-goldbach-cut-7e07b37901f8cfb12fa6bb45",
    "L-goldbach-cut-7f4d74b8ee2ccbde8ebab918",
    "L-goldbach-cut-8038881d52c525fd58312782",
    "L-goldbach-cut-809443f05dd96b1004378037",
    "L-goldbach-cut-817b293c4e99171e74127c97",
    "L-goldbach-cut-82797e53d80c4a459f42c31b",
    "L-goldbach-cut-82e959f2cea97cb4e1337dae",
    "L-goldbach-cut-8312a8834eb25c44982d9e9f",
    "L-goldbach-cut-8333773a581a76a80c674047",
    "L-goldbach-cut-836feedce41ddf6ddbb7b5a3",
    "L-goldbach-cut-83b992944ebbed4c398ca8a4",
    "L-goldbach-cut-84387833b0dadd93408d57d1",
    "L-goldbach-cut-8467803baa6854100d446ebb",
    "L-goldbach-cut-8474cfc34ca843832ef7743b",
    "L-goldbach-cut-852027f283f3bef1872f4fec",
    "L-goldbach-cut-8535988d94c474ae7c4b1e9d",
    "L-goldbach-cut-861af4a14815918aa65f1968",
    "L-goldbach-cut-870e5821bb35cbea2278e8b5",
    "L-goldbach-cut-876aa99ac7f1cce3eb556125",
    "L-goldbach-cut-8791ded72aedc67a18d18b4f",
    "L-goldbach-cut-87ddf48804d28d7a2bcab04f",
    "L-goldbach-cut-88a1aa9c0ef9ce0dd663f452",
    "L-goldbach-cut-8912cb70f23181070c89033d",
    "L-goldbach-cut-89adcbc1abd237fddab23d1d",
    "L-goldbach-cut-89dfc7f72cb5cca004c0d14f",
    "L-goldbach-cut-89fc3bfaf3da3060798cf0fa",
    "L-goldbach-cut-8a67811860395774cf021c18",
    "L-goldbach-cut-8a73d1c81446287ec44b6c48",
    "L-goldbach-cut-8a750399e442fdf80c7a5682",
    "L-goldbach-cut-8a774267dac296d72df153ce",
    "L-goldbach-cut-8b4236b134d0713f75a7ed78",
    "L-goldbach-cut-8b74fab952887cc361b3050a",
    "L-goldbach-cut-8b8c56601b131e24163a31e2",
    "L-goldbach-cut-8bded40ba3887f762398c3e3",
    "L-goldbach-cut-8be98c1999ef2e915efe322b",
    "L-goldbach-cut-8c19675b584c436cc59314fe",
    "L-goldbach-cut-8c2588ce9c88304b525894e5",
    "L-goldbach-cut-8c8cdd4fa3e2244b8888050b",
    "L-goldbach-cut-8c971890ddf1d63201c4ffbf",
    "L-goldbach-cut-8cd07e5fa265841434def810",
    "L-goldbach-cut-8ce91b88c25eff88aa5e994e",
    "L-goldbach-cut-8d8be8e660cdcdc72f8885c7",
    "L-goldbach-cut-8db64057088640e407fa4510",
    "L-goldbach-cut-8e0fdfc2b70180e9ab70f870",
    "L-goldbach-cut-8f390f357a8f4220038d4947",
    "L-goldbach-cut-8f40a68ff6adc92528a4a594",
    "L-goldbach-cut-8f639050b49883ed15445c35",
    "L-goldbach-cut-8f6e6732ce75849a124cdc91",
    "L-goldbach-cut-902043ca991c5f6f0160a854",
    "L-goldbach-cut-9057c7842ab93d414494323b",
    "L-goldbach-cut-90f22efdc2b5d2c3a123c651",
    "L-goldbach-cut-912c938106b5c25f04a60345",
    "L-goldbach-cut-915d5090d7d69c2dcd4ddd88",
    "L-goldbach-cut-917934868189c96a4113117a",
    "L-goldbach-cut-917e34c2ea1b2361b2f775a7",
    "L-goldbach-cut-91bc15b62d7349cc9ea2a30e",
    "L-goldbach-cut-921a4043fa0d4409e060daad",
    "L-goldbach-cut-934cc9cc285f18b3e60c773a",
    "L-goldbach-cut-937da55a61b14460db0558dc",
    "L-goldbach-cut-94a2fbd0326807c4a1f77344",
    "L-goldbach-cut-950a36cf6c58938f5b4fa141",
    "L-goldbach-cut-956a22743a2ba66a0814a728",
    "L-goldbach-cut-95d01ddad63a110d63484440",
    "L-goldbach-cut-95e9e8a79f19b5bf0652d9f6",
    "L-goldbach-cut-97277361a9a326cfb96dfc63",
    "L-goldbach-cut-98900f8e866cb9f65eed91d5",
    "L-goldbach-cut-98cccb4249babf560e5501be",
    "L-goldbach-cut-98e77cf508c112c342549166",
    "L-goldbach-cut-98f1e6ed95f1987072b71616",
    "L-goldbach-cut-991fba3dc9691a61bf8f6a62",
    "L-goldbach-cut-9a27b20d87a025e261c188a0",
    "L-goldbach-cut-9a669349a5a2ab371ac291d4",
    "L-goldbach-cut-9b2e408a744a73fb18cc85cb",
    "L-goldbach-cut-9b422e10b9bb2817d686d4cd",
    "L-goldbach-cut-9b7f7e6adc47a52cd6384eb9",
    "L-goldbach-cut-9bf9e19d1eeade0994ffbc73",
    "L-goldbach-cut-9cf4fd323ae73c77f4d448f0",
    "L-goldbach-cut-9cf8b2b7020fc2b446e78a08",
    "L-goldbach-cut-9e510890f78b98c699cd88c9",
    "L-goldbach-cut-9e665313f511e04926555456",
    "L-goldbach-cut-9e6934976343c25c1739f883",
    "L-goldbach-cut-9eeac441ecf3e75635489010",
    "L-goldbach-cut-9ef8731225d944f621f2d871",
    "L-goldbach-cut-9f1be57250cb12a50413b978",
    "L-goldbach-cut-9f24f4a2a517fbf954004386",
    "L-goldbach-cut-9f68e955d3aefcb6024f18ae",
    "L-goldbach-cut-9fd92ca1eb59c5aeee12a83c",
    "L-goldbach-cut-a02b1e66c58ae8104e91f54a",
    "L-goldbach-cut-a0608f5737e6db66e1856f11",
    "L-goldbach-cut-a19cce8d83d1a549e6787858",
    "L-goldbach-cut-a19faddad0588bddb9af2f0e",
    "L-goldbach-cut-a278927a04a0f894ec41393e",
    "L-goldbach-cut-a2c25362f33d5334b70aa902",
    "L-goldbach-cut-a2d7bcd1ed4aa4785486b58c",
    "L-goldbach-cut-a30fd009c2ea2952523b8413",
    "L-goldbach-cut-a3d1b750d0a2b54a4809da15",
    "L-goldbach-cut-a43c2fd087dabd42986042c7",
    "L-goldbach-cut-a44fe3d7814ead8dcf4dfb67",
    "L-goldbach-cut-a489855d91035d7ec4069293",
    "L-goldbach-cut-a4aa0b90096f417aeea1dddb",
    "L-goldbach-cut-a4d516a3a6c7ef90a2f3b5b7",
    "L-goldbach-cut-a50ccc9ce378567b79c577f6",
    "L-goldbach-cut-a50f0b1b950997bc62015155",
    "L-goldbach-cut-a524a6ca93e2b7922b3ecc4f",
    "L-goldbach-cut-a53df537372e8abced6092f9",
    "L-goldbach-cut-a5fdb2ff3f516c2c9921833b",
    "L-goldbach-cut-a6166c186675a36596379a79",
    "L-goldbach-cut-a64bdd92138bc0df1d23d133",
    "L-goldbach-cut-a7139871ace81aa46d790b67",
    "L-goldbach-cut-a7333324bc5804e5d42aeece",
    "L-goldbach-cut-a74a5f42dcb470a86f9d4c61",
    "L-goldbach-cut-a74ae05126f2c733fedadf52",
    "L-goldbach-cut-a7f02b432e75d4cb09fda226",
    "L-goldbach-cut-a87b01bc447ef75e28a0e8b3",
    "L-goldbach-cut-a897910265227402b63b2351",
    "L-goldbach-cut-a8f269c4323cea669ca2e209",
    "L-goldbach-cut-a91cd63239655a5ee2fc51ea",
    "L-goldbach-cut-a92fd3e49bce06893a30b652",
    "L-goldbach-cut-a93480050665e7c7ad14b026",
    "L-goldbach-cut-a9955e3141eed44abb4a93ba",
    "L-goldbach-cut-a9e10780c7f11e7e709e1c68",
    "L-goldbach-cut-aa389335d0fa4030a5630be5",
    "L-goldbach-cut-aad0385d46d5e4a005187b43",
    "L-goldbach-cut-aaf54634e62a505ecd788efb",
    "L-goldbach-cut-ab690ff1ff1e54c783ea6ef8",
    "L-goldbach-cut-ab7532ec63f12fed7f596204",
    "L-goldbach-cut-ab872f599af50ddc9a8212ff",
    "L-goldbach-cut-abf52b3da0528b2636c1f33d",
    "L-goldbach-cut-ac0ba378244c29a0bbc6c229",
    "L-goldbach-cut-ac3803fca1360dcf53a233b7",
    "L-goldbach-cut-aca835ca02bf47154049456b",
    "L-goldbach-cut-acbbbe62afaf5ca6db7aef25",
    "L-goldbach-cut-acd9a4786a528a15f9d1673a",
    "L-goldbach-cut-acf5040112186ab9893d295d",
    "L-goldbach-cut-acf5cbf5b4b7e7da314afbdc",
    "L-goldbach-cut-ad90f1be8aaeaef2b9677468",
    "L-goldbach-cut-ad9b2997ac4b2ecdb26d14c2",
    "L-goldbach-cut-adfbe3186c4ed0b7492166c6",
    "L-goldbach-cut-ae39fc485b13d63edea41961",
    "L-goldbach-cut-aee135cd068d53aac7c16a5d",
    "L-goldbach-cut-aef362306ba784d6b0a12471",
    "L-goldbach-cut-af0d074031086752032a39c8",
    "L-goldbach-cut-af50fecfc4ec7e68ce281558",
    "L-goldbach-cut-b06522c5092e2c5a95de7946",
    "L-goldbach-cut-b06c07d69ca6733bc740faf5",
    "L-goldbach-cut-b0894a525680bd74d3459650",
    "L-goldbach-cut-b0bff4117ca08b95a747eab6",
    "L-goldbach-cut-b0fbad0b39da226ad2631ff3",
    "L-goldbach-cut-b1840caafa76e733e60a11a1",
    "L-goldbach-cut-b18b48723cf655e8ab0c9d62",
    "L-goldbach-cut-b1c4b343462f5d2e439f4764",
    "L-goldbach-cut-b1c9f20984505ab9d6f41ad1",
    "L-goldbach-cut-b2b7b370fea4bb25bdceb4a5",
    "L-goldbach-cut-b32c1d27922c5166f260023c",
    "L-goldbach-cut-b35c60d4581b1b2f19b76965",
    "L-goldbach-cut-b3621b01d2715fc74ccb236d",
    "L-goldbach-cut-b3dfc685c73634dc8bff2c51",
    "L-goldbach-cut-b3ebe222a82bb84cd3a8d927",
    "L-goldbach-cut-b48573e403a8d8d6c16f0db7",
    "L-goldbach-cut-b57665748e94e3a59cc01c8f",
    "L-goldbach-cut-b5a96839f57b8bbcb26fb308",
    "L-goldbach-cut-b5fc5f9eba67ab550bcee284",
    "L-goldbach-cut-b651eebfc959e399d61e141e",
    "L-goldbach-cut-b656578360c3af5698cc2882",
    "L-goldbach-cut-b664f921e8f212184b4e75cd",
    "L-goldbach-cut-b6ae12e39c90361601d9cbc3",
    "L-goldbach-cut-b6ed78cf0d0837d46685ebb8",
    "L-goldbach-cut-b7374fc81df8ecdd6b652c88",
    "L-goldbach-cut-b73948e84c4a1fb1f5e13e54",
    "L-goldbach-cut-b81c1768ce64bdae582e2fdf",
    "L-goldbach-cut-b81c690d0518b204cc13d34b",
    "L-goldbach-cut-b850be577cd3508166a1f84f",
    "L-goldbach-cut-b86b547d91b79eb5f23ad6db",
    "L-goldbach-cut-b955fb4dd844f91b71bfabe2",
    "L-goldbach-cut-b999d0899141819095741bcc",
    "L-goldbach-cut-b9dbb5de436a0862e7249fdd",
    "L-goldbach-cut-bb395ce07d4194ae7213d5a4",
    "L-goldbach-cut-bb8db5539ca5b38ddea50e89",
    "L-goldbach-cut-bb9782de1a387e3a3c554c6a",
    "L-goldbach-cut-bbbaaa64935c388162443f2a",
    "L-goldbach-cut-bbc0081abcf7c8039dc972f6",
    "L-goldbach-cut-bbd626e377335baddf0f78d3",
    "L-goldbach-cut-bc41b01f0a1726b365525de4",
    "L-goldbach-cut-be5035c3cbc1679a63022f84",
    "L-goldbach-cut-be9f1fd5214a4ac3246ea5ab",
    "L-goldbach-cut-beca9d61c71201cec1ceeb1b",
    "L-goldbach-cut-bf1ad1e82726d356b34f8055",
    "L-goldbach-cut-bf3c3e96bac67e952d188b73",
    "L-goldbach-cut-bfa6109dad5ed963cec5146f",
    "L-goldbach-cut-bfd3c74a6eced010f9c21c47",
    "L-goldbach-cut-c05259562c2631f07218d0d2",
    "L-goldbach-cut-c0f2cc84221fc539443c813e",
    "L-goldbach-cut-c106d5542170955c4df9f75f",
    "L-goldbach-cut-c14b9bc500dd29d540343781",
    "L-goldbach-cut-c1964a55e9a8644b37bb18db",
    "L-goldbach-cut-c1ee253ba10fa2e0fe11b059",
    "L-goldbach-cut-c28b2001b33dfd433f2fa308",
    "L-goldbach-cut-c298be249cbc85eb8c0d0828",
    "L-goldbach-cut-c2a4c92ac58d68c589c4564c",
    "L-goldbach-cut-c2aabd276da2171adc65041a",
    "L-goldbach-cut-c324835e7d094a04dcfb958b",
    "L-goldbach-cut-c33b0c15f65d8399b66cc97b",
    "L-goldbach-cut-c37f7a7c14aea28e069c1b9e",
    "L-goldbach-cut-c3dda1d93c025e50695754b6",
    "L-goldbach-cut-c4073170396c29328645847d",
    "L-goldbach-cut-c45444cc2cec5e1d614158c0",
    "L-goldbach-cut-c4ef01351dec9446e6565ab1",
    "L-goldbach-cut-c57899ac2ab86a58ab57cac9",
    "L-goldbach-cut-c5a12a9b18d31181905cf5c4",
    "L-goldbach-cut-c69e8f22cbf34272f806eb5d",
    "L-goldbach-cut-c69ff96dd27b279d2abd2b10",
    "L-goldbach-cut-c6b66a192baedb6ba9f1cf64",
    "L-goldbach-cut-c6e33fccbb12d92011ab117d",
    "L-goldbach-cut-c7e3c25253c2cce33a2c27dc",
    "L-goldbach-cut-c82fd8b0e28f605f71c35b03",
    "L-goldbach-cut-c84933dedc6d4ddfd47ce24b",
    "L-goldbach-cut-c861867c51b9e82863d0819e",
    "L-goldbach-cut-c8d70b2db725a7550a998aa7",
    "L-goldbach-cut-c92e3bd99dc10c96f483456c",
    "L-goldbach-cut-c9364cf718bd04ead568ad0d",
    "L-goldbach-cut-c961f380524c9f99a2d8bde1",
    "L-goldbach-cut-c9633939e320379822103498",
    "L-goldbach-cut-c97f1751a96f29f0095571aa",
    "L-goldbach-cut-ca2db0bf80409e025099ab43",
    "L-goldbach-cut-caa494835cf7867e000652e7",
    "L-goldbach-cut-caaa17091399b8c2155e669a",
    "L-goldbach-cut-cb05175110d0b50e62ebef22",
    "L-goldbach-cut-cb61a9969915c94f1579d24b",
    "L-goldbach-cut-cbc263c95b139c739dad10a2",
    "L-goldbach-cut-cbd7fabc58fe95de117017f7",
    "L-goldbach-cut-cc0907e33538780537f0e07f",
    "L-goldbach-cut-cc4b15b885967ea4663d9c81",
    "L-goldbach-cut-cc757ec7caf7d43f7c7ce82f",
    "L-goldbach-cut-cca3bd6a9c0200cadb0ad500",
    "L-goldbach-cut-ccea707372c4f352f6999a61",
    "L-goldbach-cut-cd1070aafbd0c0e2f4972771",
    "L-goldbach-cut-cd6eebec79ac9d46657952eb",
    "L-goldbach-cut-cdd88a600b7020b3e70b6635",
    "L-goldbach-cut-cddac25a1db6c929ae38cec5",
    "L-goldbach-cut-cddf24893d4dc3224bc9439d",
    "L-goldbach-cut-ce0317e9fe31280c8dc633ec",
    "L-goldbach-cut-ce90653a321f4322354e5466",
    "L-goldbach-cut-cebaf4acdd26dde741506bf6",
    "L-goldbach-cut-cf31ee0035dd0c15996af01a",
    "L-goldbach-cut-cf9ddd268acbbe8832b4cebc",
    "L-goldbach-cut-cfa0b9ca1b64af5693c9d8c7",
    "L-goldbach-cut-cfaea52227b74adf9a50171d",
    "L-goldbach-cut-cfc4456e5e267b2e38aabc8b",
    "L-goldbach-cut-d00d884e4c19147160ff28d5",
    "L-goldbach-cut-d0c2786404df922ac452d371",
    "L-goldbach-cut-d0ca8235da31cfd96b75a04f",
    "L-goldbach-cut-d0d984463f073f831ca6427a",
    "L-goldbach-cut-d0f109081b44d426315df8b7",
    "L-goldbach-cut-d114212d6c52bf3acc0a2d0c",
    "L-goldbach-cut-d1489cb6fd3b946138f9cbf4",
    "L-goldbach-cut-d1826185c84a339cc7d86eef",
    "L-goldbach-cut-d1ee231d9f803a2b4a709d6e",
    "L-goldbach-cut-d200d70e89927f9eb7a52ab0",
    "L-goldbach-cut-d2226dc26ed69317c5474aa9",
    "L-goldbach-cut-d2f864b944c7717950fe40a3",
    "L-goldbach-cut-d306e56badaecc314904e648",
    "L-goldbach-cut-d3e734e8fd3a0edd50292ec1",
    "L-goldbach-cut-d444bba869fbec5fe5a581a6",
    "L-goldbach-cut-d448a429e8a4eb020643db3d",
    "L-goldbach-cut-d4cbb1f294e0c1120a7e7eb9",
    "L-goldbach-cut-d523722a018d543b40d0fdbb",
    "L-goldbach-cut-d553c5e489b135db6cb1dc5b",
    "L-goldbach-cut-d6659f1c16e35e582958aa61",
    "L-goldbach-cut-d672419f9e282600afbd1725",
    "L-goldbach-cut-d6b397e08c2e5fdcff9d73d7",
    "L-goldbach-cut-d75fc92548dc2af6cc9fd448",
    "L-goldbach-cut-d7c6a71fd8ede82d3cf647d1",
    "L-goldbach-cut-d7d0f5c543d7a4b7315b7ae8",
    "L-goldbach-cut-d7eb5af2774e7c70e921128c",
    "L-goldbach-cut-d8228d266a2eb4116fbd2816",
    "L-goldbach-cut-d849e59a60a5b00625c79008",
    "L-goldbach-cut-d84a87647b55cae6910eeb5c",
    "L-goldbach-cut-d8a6bcb973c9aec80249f00f",
    "L-goldbach-cut-d8c3f2642a165d1fb0f50d0b",
    "L-goldbach-cut-da2e53820ebfaafc742ebdcf",
    "L-goldbach-cut-db82c5bbf886d16402ef771d",
    "L-goldbach-cut-dbce9deb1697cb317caaf91b",
    "L-goldbach-cut-dd027e79452c1b2684e08edd",
    "L-goldbach-cut-dd1a6d81e42ba543b36e7239",
    "L-goldbach-cut-dd1bf749587af84f721f5024",
    "L-goldbach-cut-dd73c60dfae421e085fd7f02",
    "L-goldbach-cut-dd93b03bb2e9578cbc75aa19",
    "L-goldbach-cut-dddb9a652e1087250c72bb18",
    "L-goldbach-cut-ddf812610e5ac79fcdd6919d",
    "L-goldbach-cut-de8571b1e02b04bf61ffc074",
    "L-goldbach-cut-de91ed182d22bbc7baa19e0a",
    "L-goldbach-cut-de939e786df445d4e8d0faf9",
    "L-goldbach-cut-dec6c623e5661c355658e21b",
    "L-goldbach-cut-df2542b4f39010386d955d3b",
    "L-goldbach-cut-dfa5d522e7a1a43fbe31bbf3",
    "L-goldbach-cut-dfad9a49a235966dbc4c6c30",
    "L-goldbach-cut-e007d175d2842517a3de43ca",
    "L-goldbach-cut-e016d459347e0c9bfee9cff5",
    "L-goldbach-cut-e0263c8991518850ae2d4a45",
    "L-goldbach-cut-e06ba99d923d4d969d77a699",
    "L-goldbach-cut-e0ddd3d0f27589398aed9d49",
    "L-goldbach-cut-e1640339741d868d61651d3c",
    "L-goldbach-cut-e1e26934d71636798b10a5c5",
    "L-goldbach-cut-e22dd774be5a51f8205056d1",
    "L-goldbach-cut-e35f9dfbba99169f375fd88b",
    "L-goldbach-cut-e363ea97c93171edebaac73d",
    "L-goldbach-cut-e3c74849f0c85c5bd86f0de5",
    "L-goldbach-cut-e3f859c19b669307387ec710",
    "L-goldbach-cut-e4397b0d943516c734d4fbc1",
    "L-goldbach-cut-e43e34b9192c7154c45cd3ab",
    "L-goldbach-cut-e442aa2577387e6c921214a4",
    "L-goldbach-cut-e44d56f070b920391a538217",
    "L-goldbach-cut-e4616dff33c8318f3f093a3a",
    "L-goldbach-cut-e49204be9dc2b8e0f603dc79",
    "L-goldbach-cut-e4ca60bb7db52c3dffdc3a3d",
    "L-goldbach-cut-e5b4d9a7a5ed100a93e04848",
    "L-goldbach-cut-e6419b0a691b795aeef7f029",
    "L-goldbach-cut-e684da5a734d36008895f442",
    "L-goldbach-cut-e69e6d767a1789e6bccfdef2",
    "L-goldbach-cut-e6de7e2f803420070f9c86a2",
    "L-goldbach-cut-e6ed8ce93f60eb19d7b70ad5",
    "L-goldbach-cut-e70003f6d58469fab944f042",
    "L-goldbach-cut-e702a95ab669998b51ba3a6f",
    "L-goldbach-cut-e73dcacce46d487ac81f33a8",
    "L-goldbach-cut-e7e84ceef9977803512759b4",
    "L-goldbach-cut-e82709014fc217aba9195f37",
    "L-goldbach-cut-e82add5d162f6b1361c1aa9d",
    "L-goldbach-cut-e83f5cae9b143143d5096382",
    "L-goldbach-cut-e86457758db1fcbb2e86f899",
    "L-goldbach-cut-e8a195ae5e658b33d155a82f",
    "L-goldbach-cut-e8a8cefcbe533cb6484f1603",
    "L-goldbach-cut-e94b529c1beada626a65046d",
    "L-goldbach-cut-e9b5d0d842d916ab94945fcb",
    "L-goldbach-cut-e9edd9b8b37d3c167191e934",
    "L-goldbach-cut-e9f6502da9cbd24625d1a6cc",
    "L-goldbach-cut-ea88180b63a7fbae287c1934",
    "L-goldbach-cut-eaa7c6f7a3663216933e4981",
    "L-goldbach-cut-eb1c6d954754e8bd69d6ef5f",
    "L-goldbach-cut-eb3a5169b5ec1d887272e57b",
    "L-goldbach-cut-ebd0f6654e60d89da6c6c0f7",
    "L-goldbach-cut-ebda2e5696ad9011eb38e22e",
    "L-goldbach-cut-ebedc5e04774649371b73715",
    "L-goldbach-cut-ebef0364d7174814abd151af",
    "L-goldbach-cut-ebf806f4f3c225d54c4bcd14",
    "L-goldbach-cut-ec436bba40a8f8895e914209",
    "L-goldbach-cut-ec5373998ab90738f001bf49",
    "L-goldbach-cut-ec74707f0b03981c06a5f02d",
    "L-goldbach-cut-eca2621e20738869a49810a1",
    "L-goldbach-cut-ecb53e45f516806b148d05a6",
    "L-goldbach-cut-ecd0e82ef6beb6b92495281b",
    "L-goldbach-cut-ecd6db38bd2c328def69ada6",
    "L-goldbach-cut-ed47bc4334de86926f9a991d",
    "L-goldbach-cut-ed80da70d3c644513f4027b1",
    "L-goldbach-cut-ed8e0a1c4e021b64ab2eb18e",
    "L-goldbach-cut-ed8e682394c4b8f760f67e5f",
    "L-goldbach-cut-edd33ccf1e1937e9ffcf01fb",
    "L-goldbach-cut-edeb65225b6a00446482c400",
    "L-goldbach-cut-edffa4fb599639603b779242",
    "L-goldbach-cut-ee65927f1e161cd7bc31d1be",
    "L-goldbach-cut-eeb1dc653a3c0d629f81874f",
    "L-goldbach-cut-ef1c9219e04f076f20f9d009",
    "L-goldbach-cut-efba3b682ea7e9696673c6b6",
    "L-goldbach-cut-f00213935966e55b34c10284",
    "L-goldbach-cut-f00dc52737af323d7259b69c",
    "L-goldbach-cut-f02de6d26e0c6b2129a78605",
    "L-goldbach-cut-f02ec5647ec0517303165344",
    "L-goldbach-cut-f06f4640e394d416a406232a",
    "L-goldbach-cut-f0d3b6650b74b79b8089bb85",
    "L-goldbach-cut-f0f21288724adb739eb265c5",
    "L-goldbach-cut-f236d8edb2e78cdbe38508ac",
    "L-goldbach-cut-f2e1d99d2108bf7813732130",
    "L-goldbach-cut-f33071a45165453264646efd",
    "L-goldbach-cut-f3b21cbe1d71086dc231a4a2",
    "L-goldbach-cut-f3b8295147feeadf4ba8e477",
    "L-goldbach-cut-f3e7a3e20629caa423d38d8f",
    "L-goldbach-cut-f3fa9d48f578040be6ceff24",
    "L-goldbach-cut-f4329697d080a9cd3944119f",
    "L-goldbach-cut-f43cf436fb2466e130d05cd6",
    "L-goldbach-cut-f4519b86b2d5b3e5c8bfcc8e",
    "L-goldbach-cut-f488507aea050735db78964c",
    "L-goldbach-cut-f48e38de01670eb7d812c641",
    "L-goldbach-cut-f5b7b74ab23ac88cd6fb4ad7",
    "L-goldbach-cut-f5cb07c6e41a9466afbf6aba",
    "L-goldbach-cut-f660bcfe79b97b8cbb00ca8e",
    "L-goldbach-cut-f712104bc5855598aa3a9e09",
    "L-goldbach-cut-f71f8c3d84b8363f6f2a7975",
    "L-goldbach-cut-f75e3abab42a3088dd3b7aa6",
    "L-goldbach-cut-f812e9d56cbd911715431b47",
    "L-goldbach-cut-f840cfca75f1274f63db6d09",
    "L-goldbach-cut-f92b7d76dd31147c38d2f8af",
    "L-goldbach-cut-f96228fcbf2bc1772a0c5efd",
    "L-goldbach-cut-f999588d6b321c4744ef9482",
    "L-goldbach-cut-fa07c7207992ab5e67083656",
    "L-goldbach-cut-fa08938e45b413c58628be6e",
    "L-goldbach-cut-fa5dd8a08e5aaf2b8a7d80f2",
    "L-goldbach-cut-fa6f9e6a8fc39c32f3d2b332",
    "L-goldbach-cut-faa55fdfe2bfc4277c4b1e15",
    "L-goldbach-cut-fade14e448959ba82a269f0c",
    "L-goldbach-cut-faf7a3f63284dea7220001c5",
    "L-goldbach-cut-fba3e40ec3e7780c9ffed368",
    "L-goldbach-cut-fbfbf3ca427805eb9ff28b06",
    "L-goldbach-cut-fc03ca3d07d1d6615c11dcb0",
    "L-goldbach-cut-fc46cbd85d9332a71220e591",
    "L-goldbach-cut-fc5bf9f3f46458c155130af1",
    "L-goldbach-cut-fc875d4f682181da96a15d43",
    "L-goldbach-cut-fd1c474967efebf965266fdf",
    "L-goldbach-cut-fd4f14ba76c3bb16a1f727af",
    "L-goldbach-cut-fd92dcf55e7917f02fc3c05a",
    "L-goldbach-cut-fe21c58e76d602d603ac80b6",
    "L-goldbach-cut-ff1d37b8a5b6d523f0b89178",
    "L-goldbach-cut-ffe39d6552aa46af22f63be1",
    "L-no-three-in-line-cut-01fad97cafe545ae8ea3a67a",
    "L-no-three-in-line-cut-0b295fa5e3c1f4975a77506e",
    "L-no-three-in-line-cut-0eaf95a5c43f9cbd1c54161a",
    "L-no-three-in-line-cut-12874f25750ba1742e3cbbf0",
    "L-no-three-in-line-cut-2bbf739d05aa553c8a429e68",
    "L-no-three-in-line-cut-300ecafc038c80c114649c79",
    "L-no-three-in-line-cut-3539fdbe617d2873a2f1610d",
    "L-no-three-in-line-cut-40c8af1a1302be5846d0f218",
    "L-no-three-in-line-cut-4315c5402926c3a64a6b79fe",
    "L-no-three-in-line-cut-488fb8c9e320ef04a72b648e",
    "L-no-three-in-line-cut-4c6195914a662a32b15f90ee",
    "L-no-three-in-line-cut-4f95cae7799c9c071f279c05",
    "L-no-three-in-line-cut-522f041a7dc50da15c49e29d",
    "L-no-three-in-line-cut-5c48f74b5a9b8c8f73eab0b5",
    "L-no-three-in-line-cut-5d2e77fc04e35245fc986632",
    "L-no-three-in-line-cut-5e4f6c60e931cd24684d1205",
    "L-no-three-in-line-cut-670b03af32cc98bff4bb7091",
    "L-no-three-in-line-cut-6cce2c5c74560e230d3699dd",
    "L-no-three-in-line-cut-7d797e26717792542b45ea07",
    "L-no-three-in-line-cut-83794cee3aa050c8701aac91",
    "L-no-three-in-line-cut-861b7cb0fbf76099a8a51b63",
    "L-no-three-in-line-cut-900e1fffe01260f93008565e",
    "L-no-three-in-line-cut-91dea54f02dccc05f33d377a",
    "L-no-three-in-line-cut-96cb2e179e5c84ee1f38d4dd",
    "L-no-three-in-line-cut-9f2f14bd97841beabf1441ad",
    "L-no-three-in-line-cut-a16119f8cafacb2bb231eabf",
    "L-no-three-in-line-cut-a170b4306e907bbdba787103",
    "L-no-three-in-line-cut-b037a51129518b51c3cff45d",
    "L-no-three-in-line-cut-b3d0691749dd5d07bc3ddca3",
    "L-no-three-in-line-cut-b75fc473b6a3153006cc0da4",
    "L-no-three-in-line-cut-bd24dc62bb0e23d5b24d1bac",
    "L-no-three-in-line-cut-bf2cf248811fb3e1e90466d9",
    "L-no-three-in-line-cut-c0753b1cfbcf970c24dea3a8",
    "L-no-three-in-line-cut-c19a6c60b5bfc733eff77f6e",
    "L-no-three-in-line-cut-cc8204662e6352ea9eee558c",
    "L-no-three-in-line-cut-ceb89f2f0cf183469841cd81",
    "L-no-three-in-line-cut-d06196430315b1f77d57ebcf",
    "L-no-three-in-line-cut-d71cc67bb7f5e701527b23d1",
    "L-no-three-in-line-cut-e5dc7399bb335144ff6ddaca",
    "L-no-three-in-line-cut-ec2aaa66d1b26bd0a8db451f",
    "L-no-three-in-line-cut-f1691f82f65b7aafb6a76d53",
    "L-no-three-in-line-cut-f73f09fe8b4807387d9f5658",
    "L-no-three-in-line-cut-fb4a3029c839c6542a0a2d26",
    "L-quadratic-primes-cut-00594f00523971543dfaa1dd",
    "L-quadratic-primes-cut-0764ef2cc282b9761015a627",
    "L-quadratic-primes-cut-12d437bb2aa12239fcdfa140",
    "L-quadratic-primes-cut-15b89bc7f7148b012f092509",
    "L-quadratic-primes-cut-1bc8c252bca91015637b9c75",
    "L-quadratic-primes-cut-29e9ae5621c494f576cd24f3",
    "L-quadratic-primes-cut-2a27fd9fbede352d5541b580",
    "L-quadratic-primes-cut-3299b3ea9950144f86f38fd1",
    "L-quadratic-primes-cut-33aab972329b2b91b9aa948c",
    "L-quadratic-primes-cut-35eee663fa65adbed858f760",
    "L-quadratic-primes-cut-4bec4f9a0c4b02d774eb0544",
    "L-quadratic-primes-cut-4c6301f00e77d47e4d75cf89",
    "L-quadratic-primes-cut-527d11bf3f997273afb96be3",
    "L-quadratic-primes-cut-52fcabea281d9ff3ee5d4c94",
    "L-quadratic-primes-cut-55300b98ffe8d80c9fb43f99",
    "L-quadratic-primes-cut-5adaeee8891dd8b00205a22e",
    "L-quadratic-primes-cut-61a92aa1d4e0c12e23a64cfb",
    "L-quadratic-primes-cut-624d8bd7c956c8da4819ae69",
    "L-quadratic-primes-cut-6a6772bdc6679a644c953779",
    "L-quadratic-primes-cut-6b8fda421d0f97acd9a4a33f",
    "L-quadratic-primes-cut-731639161d344a3197cedb23",
    "L-quadratic-primes-cut-7528abc4397437fcfd637f37",
    "L-quadratic-primes-cut-7f2665127ad606719344bfa7",
    "L-quadratic-primes-cut-8438330f238b54efc31d216a",
    "L-quadratic-primes-cut-8550f6705bcc3544499f3309",
    "L-quadratic-primes-cut-874414d4f80eb8d8617987fa",
    "L-quadratic-primes-cut-8d158e3dc161f2568be08321",
    "L-quadratic-primes-cut-8fb691eb3b7bdcf0ed4f8ae3",
    "L-quadratic-primes-cut-979e357b506d1cad2ed9af16",
    "L-quadratic-primes-cut-9904ae33e75773a63f293ecd",
    "L-quadratic-primes-cut-9c281af90a10104578ebb3b4",
    "L-quadratic-primes-cut-9f4050676aa93882782c60e5",
    "L-quadratic-primes-cut-a53f6b2b0ca02c85ecab1d8e",
    "L-quadratic-primes-cut-ab5a505b912dd05ed0e3d957",
    "L-quadratic-primes-cut-b40b97d8d44ef47df6a356dc",
    "L-quadratic-primes-cut-be6f2c8334d40bb2636d183c",
    "L-quadratic-primes-cut-c191c6988eb5781edd21c55e",
    "L-quadratic-primes-cut-c1cea399a93b4e8db36dd827",
    "L-quadratic-primes-cut-c380af3255e81a4a1317de65",
    "L-quadratic-primes-cut-c411c3e808ffb8a90900ac1c",
    "L-quadratic-primes-cut-c45d653190be29a1b815b234",
    "L-quadratic-primes-cut-c9757a2d4d9bf606bec237e2",
    "L-quadratic-primes-cut-cb1033022352259e67cf777c",
    "L-quadratic-primes-cut-cf22b7506289949eaa677faf",
    "L-quadratic-primes-cut-d16fe370d3ecec17c8158d89",
    "L-quadratic-primes-cut-d31199d514effc19afda0323",
    "L-quadratic-primes-cut-d8efe15f45b389c36dba618c",
    "L-quadratic-primes-cut-dee7a0cfbe1bb0a8939322d3",
    "L-quadratic-primes-cut-f2a55ca7804458ce4ffa1501",
    "L-quadratic-primes-cut-f5be527ec2dc0cc119c9feae",
    "L-quadratic-primes-cut-f721d567ba7ea59560828289",
    "L-quadratic-primes-cut-fb6e7211f070f86872b87e08",
    "L-square-packing-cut-016dff0863af6846eccc8b95",
    "L-square-packing-cut-02d5569c92d312342fc80842",
    "L-square-packing-cut-0fa181116c0bbe4776d3e3e8",
    "L-square-packing-cut-14a35f80326433148c3128a5",
    "L-square-packing-cut-24a9862d5b066a988045d400",
    "L-square-packing-cut-32a50befccc6c78550099f21",
    "L-square-packing-cut-4458b46a3983c0758efa908e",
    "L-square-packing-cut-5742ee12c0c81806dd794a69",
    "L-square-packing-cut-5a6444126b8c34740e20c9de",
    "L-square-packing-cut-5e07aa8ffdb1d61064445236",
    "L-square-packing-cut-611f4c0d8c6ff9164efeab51",
    "L-square-packing-cut-621c7f6e38a73ebad4287e54",
    "L-square-packing-cut-6a3182c37dccedb66444e91f",
    "L-square-packing-cut-6c0a9d5ccb3a93b2951fd3a9",
    "L-square-packing-cut-7034ad3cadc910424151bb61",
    "L-square-packing-cut-75b67ad78fa64e001b109b95",
    "L-square-packing-cut-7702bc39b6c821dc8604866d",
    "L-square-packing-cut-8756207761affd83db5d6023",
    "L-square-packing-cut-8bc7f7bd362692ba803e3a9e",
    "L-square-packing-cut-9142fa59f07ac5344ebc18b0",
    "L-square-packing-cut-978d2d80372540f2ef522dec",
    "L-square-packing-cut-98559bdfcdb1e1361dc0ee7f",
    "L-square-packing-cut-999e869c421b8b37974bf782",
    "L-square-packing-cut-9eb3621d190db2030e212757",
    "L-square-packing-cut-a4d3c151cea45591eae6602f",
    "L-square-packing-cut-ac6aa707e886119c8afc1cbe",
    "L-square-packing-cut-af3e4a1ed5edbfd1447c93f9",
    "L-square-packing-cut-b50d8dee06649013bd1e065d",
    "L-square-packing-cut-d05382df77c730336648285a",
    "L-square-packing-cut-d0d6aca2b1505fee311bf4f0",
    "L-square-packing-cut-e2c228ecb9ae03adf4633406",
    "L-square-packing-cut-eaba00af83f507684ae8ca76",
    "L-square-packing-cut-eae20f7ad7d1ade97887c7b3",
})

def cuts_enabled():
    """New cuts are frozen unless the desk process sets GOLDBACH_CUTS_ENABLED=1."""
    return os.environ.get("GOLDBACH_CUTS_ENABLED") == "1"
GENERATED_ID = re.compile(r"L-([a-z]+(?:-[a-z]+)*)-cut-([0-9a-f]{24})")
SCHEMA = """
CREATE TABLE IF NOT EXISTS cut_tasks (
    id TEXT PRIMARY KEY, descriptor TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reductions (
    run INTEGER PRIMARY KEY, parent TEXT NOT NULL, module TEXT NOT NULL,
    state TEXT NOT NULL, reason TEXT
);
CREATE INDEX IF NOT EXISTS reductions_by_parent ON reductions(parent, state);
CREATE TABLE IF NOT EXISTS cut_premises (
    run INTEGER NOT NULL, position INTEGER NOT NULL, child TEXT NOT NULL,
    PRIMARY KEY(run, position), UNIQUE(run, child)
);
CREATE INDEX IF NOT EXISTS cuts_using_child ON cut_premises(child);
CREATE TABLE IF NOT EXISTS assembled_proofs (
    gap TEXT PRIMARY KEY, run INTEGER NOT NULL, certificate TEXT NOT NULL
);
"""


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def target(gap, module):
    return {**gap, "module": module, "file": "lean/" + module.replace(".", "/") + ".lean"}


def cut_reason(gap, live, depth=0):
    if not cuts_enabled():
        return "cuts_closed"
    if max(gap.get("depth", 0), depth) >= MAX_DEPTH:
        return "cut_depth_limit"
    if live >= MAX_LIVE:
        return "cut_limit"
    return None


def live_depths(conn):
    """Return the longest incoming and outgoing live paths for each task."""
    incoming, outgoing = {}, {}
    for start, end, depth in conn.execute("""
        WITH RECURSIVE edges(parent, child) AS (
            SELECT r.parent, p.child FROM reductions r JOIN cut_premises p ON p.run=r.run
            WHERE r.state='live'
        ), paths(start_id, end_id, depth) AS (
            SELECT parent, child, 1 FROM edges
            UNION
            SELECT p.start_id, e.child, p.depth+1 FROM paths p
            JOIN edges e ON e.parent=p.end_id WHERE p.depth < ?
        )
        SELECT start_id, end_id, depth FROM paths
    """, (MAX_DEPTH + 1,)):
        incoming[end] = max(incoming.get(end, 0), depth)
        outgoing[start] = max(outgoing.get(start, 0), depth)
    return incoming, outgoing


def single_live_incoming_depth(conn, gap_id):
    """Return the longest incoming live cut path length ending at ``gap_id`` without scanning all reductions."""
    max_depth = 0
    parents_cache = {}

    def _parents_of(node):
        res = parents_cache.get(node)
        if res is None:
            res = tuple(dict.fromkeys(
                row[0]
                for row in conn.execute(
                    "SELECT r.parent FROM cut_premises p JOIN reductions r ON r.run = p.run "
                    "WHERE p.child = ? AND r.state = 'live'",
                    (node,),
                )
            ))
            parents_cache[node] = res
        return res

    stack = [(gap_id, 0, frozenset({gap_id}))]
    limit = MAX_DEPTH + 1
    while stack:
        cur, depth, seen = stack.pop()
        if depth >= limit:
            continue
        for parent in _parents_of(cur):
            next_depth = depth + 1
            if next_depth > max_depth:
                max_depth = next_depth
            if parent not in seen and next_depth < limit:
                stack.append((parent, next_depth, seen | {parent}))
    return max_depth


def is_cut_task_active(conn, gap_id, static_ids):
    """Single-task equivalent of ``gap_id not in inactive_tasks(conn, static_ids)``."""
    if gap_id in static_ids:
        return True
    seen = {gap_id}
    stack = [gap_id]
    while stack:
        cur = stack.pop()
        for (parent,) in conn.execute(
            "SELECT r.parent FROM cut_premises p JOIN reductions r ON r.run = p.run "
            "WHERE p.child = ? AND r.state = 'live'",
            (cur,),
        ):
            if parent in static_ids:
                if conn.execute("SELECT 1 FROM cut_tasks WHERE id = ? LIMIT 1", (parent,)).fetchone() is None:
                    return True
            if parent not in seen:
                seen.add(parent)
                stack.append(parent)
    return False


def inactive_tasks(conn, static_ids=None):
    """Dynamic tasks stay active while reachable through any live cut from a live static root."""
    if static_ids is None:
        return {key for key, in conn.execute("""
            WITH RECURSIVE reachable(gap) AS (
                SELECT DISTINCT parent FROM reductions
                WHERE state='live' AND parent NOT IN (SELECT id FROM cut_tasks)
                UNION
                SELECT p.child FROM reachable a
                JOIN reductions r ON r.parent=a.gap AND r.state='live'
                JOIN cut_premises p ON p.run=r.run
            )
            SELECT id FROM cut_tasks WHERE id NOT IN (SELECT gap FROM reachable)
        """)}
    cut_ids = {key for key, in conn.execute("SELECT id FROM cut_tasks")}
    if not cut_ids:
        return set()
    live_edges = {}
    for parent, child in conn.execute("""
        SELECT r.parent, p.child
        FROM reductions r JOIN cut_premises p ON p.run = r.run
        WHERE r.state = 'live'
    """):
        live_edges.setdefault(parent, []).append(child)
    reachable = set()
    stack = [p for p in live_edges if p not in cut_ids and p in static_ids]
    while stack:
        node = stack.pop()
        if node in reachable:
            continue
        reachable.add(node)
        stack.extend(live_edges.get(node, ()))
    return cut_ids - reachable


def live_cut_children(conn):
    """Return {parent_id: [[child1, ...], ...]} for all live dynamic cuts."""
    by_run = {}
    parents = {}
    for run, parent, child in conn.execute("""
        SELECT r.run, r.parent, p.child
        FROM reductions r JOIN cut_premises p ON p.run = r.run
        WHERE r.state = 'live'
        ORDER BY r.run, p.position
    """):
        parents[run] = parent
        by_run.setdefault(run, []).append(child)
    grouped = {}
    for run, children in by_run.items():
        grouped.setdefault(parents[run], []).append(children)
    return grouped


def _is_verified_refuted(gid, gap, refuted_ids):
    if gid in refuted_ids:
        return True
    ref = gap.get("refutation") if isinstance(gap, dict) else None
    return isinstance(ref, dict) and ref.get("status") == "verified"


_SR_INDEX_LOCK = Lock()
_SR_INDEX_CACHE = None


def _sr_index_for(all_gaps):
    """Build or reuse static_reductions reverse indexes for a global_gaps mapping."""
    global _SR_INDEX_CACHE
    with _SR_INDEX_LOCK:
        cached = _SR_INDEX_CACHE
        if cached is not None and cached[0] is all_gaps and cached[1] == len(all_gaps):
            return cached[2], cached[3]
    sr_parents_of = {}
    bridge_targets_of = {}
    for pid, pgap in all_gaps.items():
        for sr in pgap.get("static_reductions", ()):
            bridge = sr.get("bridge")
            if bridge and not sr.get("bridge_verified"):
                sr_parents_of.setdefault(bridge, set()).add(pid)
                bridge_targets_of.setdefault(bridge, set()).add(pid)
            for inp in sr.get("inputs", ()):
                sr_parents_of.setdefault(inp, set()).add(pid)
    with _SR_INDEX_LOCK:
        _SR_INDEX_CACHE = (all_gaps, len(all_gaps), sr_parents_of, bridge_targets_of)
    return sr_parents_of, bridge_targets_of


def is_static_task_superseded(
    gap_id, static_gaps, is_resolved_fn, is_refuted_fn, *, global_gaps=None, global_dependents=None,
):
    """Single-task equivalent of ``gap_id in superseded_static_tasks(...)`` without full-graph fixed point."""
    if gap_id not in static_gaps:
        return False
    all_gaps = global_gaps if global_gaps is not None else static_gaps
    cgap = all_gaps.get(gap_id)
    if (
        cgap is None
        or cgap.get("dynamic")
        or cgap.get("claims_closed")
        or cgap.get("role") != "lemma"
    ):
        return False
    if global_dependents is not None:
        dependents = global_dependents
    else:
        dependents = {}
        for gid, gap in all_gaps.items():
            for dep in gap.get("depends_on", ()):
                dependents.setdefault(dep, []).append(gid)
    sr_parents_of, bridge_targets_of = _sr_index_for(all_gaps)

    resolved_memo = {}
    refuted_memo = {}
    superseded_memo = {}
    evaluating = set()

    def _refuted(gid):
        res = refuted_memo.get(gid)
        if res is None:
            g1 = all_gaps.get(gid)
            g2 = static_gaps.get(gid)
            res = bool(
                (g1 is not None and _is_verified_refuted(gid, g1, ()))
                or (g2 is not None and _is_verified_refuted(gid, g2, ()))
                or is_refuted_fn(gid)
            )
            refuted_memo[gid] = res
        return res

    def _resolved(gid):
        res = resolved_memo.get(gid)
        if res is None:
            res = bool(is_resolved_fn(gid))
            resolved_memo[gid] = res
        return res

    def _eval(cid):
        if cid in superseded_memo:
            return superseded_memo[cid]
        if cid in evaluating:
            return False
        gap = all_gaps.get(cid)
        if (
            gap is None
            or gap.get("dynamic")
            or gap.get("claims_closed")
            or gap.get("role") != "lemma"
            or _refuted(cid)
            or _resolved(cid)
        ):
            superseded_memo[cid] = False
            return False
        direct = set(dependents.get(cid, ())) | sr_parents_of.get(cid, set())
        if not direct:
            superseded_memo[cid] = False
            return False
        evaluating.add(cid)
        try:
            queue = list(direct)
            visited = {cid}
            terminal_settled = 0
            still_needed = False
            while queue:
                u = queue.pop(0)
                if u in visited:
                    continue
                visited.add(u)
                ugap = all_gaps.get(u)
                if ugap is None or _refuted(u):
                    still_needed = True
                    break
                is_implication = ugap.get("role") == "conditional" or u in bridge_targets_of
                if is_implication:
                    outs = (set(dependents.get(u, ())) | bridge_targets_of.get(u, set())) - {cid}
                    if not outs:
                        still_needed = True
                        break
                    queue.extend(outs - visited)
                else:
                    positive_u = _resolved(u) and not _refuted(u)
                    if not positive_u and not _eval(u):
                        still_needed = True
                        break
                    terminal_settled += 1
            result = (not still_needed) and terminal_settled > 0
        finally:
            evaluating.discard(cid)
        if result or not evaluating:
            superseded_memo[cid] = result
        return result

    return _eval(gap_id)


def superseded_static_tasks(
    static_gaps, resolved_ids, *, global_gaps=None, global_dependents=None, refuted_ids=frozenset(),
):
    """Identify unresolved auxiliary static lemmas ('role' == 'lemma') whose every
    non-conditional transitive downstream consumer is already positively resolved.

    Guardrails:
    - Never retires dynamic control-plane tasks ('dynamic' is truthy).
    - Never retires standalone 'target' or 'endpoint' conjectures (or untyped tasks).
    - Never treats a refuted downstream consumer as positively settled.
    - Never treats a 'conditional' implication or a static reduction's 'bridge'
      as a terminal settled consumer; traversal continues to the unconditional target.
    """
    all_gaps = global_gaps if global_gaps is not None else static_gaps
    if global_dependents is not None:
        dependents = global_dependents
    else:
        dependents = {}
        for gid, gap in all_gaps.items():
            for dep in gap.get("depends_on", ()):
                dependents.setdefault(dep, []).append(gid)

    all_refuted = set(refuted_ids)
    for mapping in (all_gaps, static_gaps):
        for gid, gap in mapping.items():
            if _is_verified_refuted(gid, gap, ()):
                all_refuted.add(gid)
    positive_resolved = set(resolved_ids) - all_refuted

    sr_parents_of, bridge_targets_of = _sr_index_for(all_gaps)

    superseded = set()
    changed = True
    while changed:
        changed = False
        for cid, cgap in all_gaps.items():
            if (
                cid in superseded
                or cid in resolved_ids
                or cid in all_refuted
                or cgap.get("dynamic")
                or cgap.get("claims_closed")
                or cgap.get("role") != "lemma"
            ):
                continue
            direct = set(dependents.get(cid, ())) | sr_parents_of.get(cid, set())
            if not direct:
                continue
            queue = list(direct)
            visited = {cid}
            terminal_settled = 0
            still_needed = False
            while queue:
                u = queue.pop(0)
                if u in visited:
                    continue
                visited.add(u)
                ugap = all_gaps.get(u)
                if ugap is None or u in all_refuted:
                    still_needed = True
                    break
                is_implication = ugap.get("role") == "conditional" or u in bridge_targets_of
                if is_implication:
                    outs = (set(dependents.get(u, ())) | bridge_targets_of.get(u, set())) - {cid}
                    if not outs:
                        still_needed = True
                        break
                    queue.extend(outs - visited)
                else:
                    if u not in positive_resolved and u not in superseded:
                        still_needed = True
                        break
                    terminal_settled += 1
            if not still_needed and terminal_settled > 0:
                superseded.add(cid)
                changed = True
    return superseded & static_gaps.keys()


def task_dispatch_metrics(
    gaps_by_id, resolved_ids, refuted_ids=frozenset(), live_cuts=None, *,
    global_gaps=None, global_dependents=None, superseded_ids=None,
):
    """Compute bottom-up DAG readiness and downstream unlock weights for task dispatch."""
    all_gaps = global_gaps if global_gaps is not None else gaps_by_id
    if global_dependents is not None:
        dependents = global_dependents
    else:
        dependents = {}
        for gid, gap in all_gaps.items():
            for dep in gap.get("depends_on", ()):
                dependents.setdefault(dep, []).append(gid)

    all_refuted = set(refuted_ids)
    for mapping in (gaps_by_id, all_gaps):
        for gid, gap in mapping.items():
            if _is_verified_refuted(gid, gap, ()):
                all_refuted.add(gid)
    positive_resolved = set(resolved_ids) - all_refuted

    if superseded_ids is None:
        superseded_ids = superseded_static_tasks(
            all_gaps, positive_resolved,
            global_gaps=all_gaps, global_dependents=dependents, refuted_ids=all_refuted,
        )

    def _lookup_gap(gid):
        return gaps_by_id.get(gid) or all_gaps.get(gid) or {}

    def _premise_blocked(cid):
        cgap = _lookup_gap(cid)
        if not cgap:
            return cid not in positive_resolved
        if cid in all_refuted or cgap.get("refutation"):
            return True
        # Stalled or manually closed unresolved children (e.g. PR #23 closed cut families)
        # must not keep pinning their parent in awaiting_premises.
        return cid not in positive_resolved and bool(cgap.get("claims_closed"))

    parents_awaiting = set()
    premise_best = {}
    extra_dependents = {}

    def _register_reduction(pid, c_list):
        total = len(c_list)
        if not total:
            return
        done = sum(1 for c in c_list if c in positive_resolved)
        score = (1000 if done == total - 1 else 100) + (100 * done) // total
        prog = f"{done}/{total}"
        for c in c_list:
            extra_dependents.setdefault(c, set()).add(pid)
            if c not in positive_resolved and not _lookup_gap(c).get("claims_closed"):
                prev = premise_best.get(c)
                if prev is None or score > prev[0]:
                    premise_best[c] = (score, prog)

    for pid, cut_lists in (live_cuts or {}).items():
        pgap = _lookup_gap(pid)
        if not pgap or pid in resolved_ids or pid in all_refuted or pgap.get("refutation"):
            continue
        valid = [
            c_list for c_list in cut_lists
            if c_list and not any(_premise_blocked(c) for c in c_list)
        ]
        if valid:
            parents_awaiting.add(pid)
            for c_list in valid:
                _register_reduction(pid, c_list)

    sr_ready_parents = {}
    for pid, pgap in all_gaps.items():
        if pid in resolved_ids or pid in all_refuted or pgap.get("refutation"):
            continue
        valid_srs = []
        ready_prog = None
        for sr in pgap.get("static_reductions", ()):
            inputs = sr.get("inputs", ())
            bridge = sr.get("bridge")
            bridge_verified = bool(sr.get("bridge_verified"))
            if not inputs or (not bridge and not bridge_verified):
                continue
            c_list = list(dict.fromkeys(inputs if bridge_verified else [*inputs, bridge]))
            if any(_premise_blocked(c) for c in c_list):
                continue
            if all(c in positive_resolved for c in c_list):
                ready_prog = f"{len(c_list)}/{len(c_list)}"
                break
            valid_srs.append(c_list)
        if ready_prog is not None:
            # Pure-web deployments have no CI static-reduction auto-assembler: once any
            # sufficient reduction has all premises resolved, unlock and prioritize the target.
            sr_ready_parents[pid] = ready_prog
            continue
        for c_list in valid_srs:
            parents_awaiting.add(pid)
            _register_reduction(pid, c_list)

    metrics = {}
    for gid, gap in gaps_by_id.items():
        known_deps = [
            d for d in gap.get("depends_on", ())
            if d in gaps_by_id or d in all_gaps
        ]
        refuted_deps = (
            []
            if gid in sr_ready_parents
            else [d for d in known_deps if d in all_refuted]
        )
        unproved_deps = (
            []
            if gid in sr_ready_parents
            else [d for d in known_deps if d not in positive_resolved]
        )
        awaiting = gid in parents_awaiting
        if awaiting:
            readiness, tier = "awaiting_premises", 2
        elif gid in sr_ready_parents:
            readiness, tier = "ready", 0
        elif refuted_deps:
            readiness, tier = "blocked_refuted", 3
        elif not unproved_deps:
            readiness, tier = "ready", 0
        else:
            readiness, tier = "deps_incomplete", 1
        best_score, best_prog = premise_best.get(gid, (0, None))
        if gid in sr_ready_parents and not awaiting:
            best_score = max(best_score, 1200)
            best_prog = sr_ready_parents[gid]
        raw_deps = set(dependents.get(gid, ())) | extra_dependents.get(gid, set())
        blocking_count = sum(
            1 for v in raw_deps
            if (v in gaps_by_id or v in all_gaps)
            and v not in resolved_ids and v not in all_refuted and v not in superseded_ids
            and v not in sr_ready_parents
            and not _lookup_gap(v).get("refutation")
        )
        metrics[gid] = {
            "readiness": readiness,
            "tier": tier,
            "unproved_deps": unproved_deps,
            "awaiting_premises": awaiting,
            "near_assembly_score": best_score,
            "reduction_progress": best_prog,
            "blocking_count": blocking_count,
        }
    return metrics


def cut_descriptor(data):
    gap = {**json.loads(data), "parallel": True}
    # This persisted cut copied the old module name from its parent before the namespace migration.
    if (gap["id"] == "L-goldbach-cut-2227bc30cdcedfaeb5f95979"
            and gap.get("imports") == ["PEqualNP.Outside.L_goldbach_skirt_paired_annulus_kernel"]):
        gap["imports"] = ["Conjectures.Goldbach.SkirtPairedAnnulusKernel"]
    if (gap["id"] in CUT_CLAIMS_CLOSED or gap["id"] in TWIN_PRIME_CUT_CLAIMS_CLOSED
            or gap["id"] in FAILING_CUT_CLAIMS_CLOSED or gap["id"] in STALLED_CUT_CLAIMS_CLOSED):
        gap["claims_closed"] = True
    elif gap["id"] in CUT_CLAIMS_EXPLICIT or gap["id"] in TWIN_PRIME_CUT_CLAIMS_EXPLICIT:
        gap["challenge_only"] = True
    return gap


_CATALOGUE_CACHE_LOCK = __import__("threading").Lock()
_CATALOGUE_CACHE: dict[str, tuple[float, int, int, tuple[int, ...], dict]] = {}
_CATALOGUE_CACHE_TTL = 10.0


def invalidate_catalogue_cache(db_file: str | None = None):
    with _CATALOGUE_CACHE_LOCK:
        if db_file is None:
            _CATALOGUE_CACHE.clear()
        else:
            _CATALOGUE_CACHE.pop(db_file, None)


def _cached_cut_tasks(conn):
    if getattr(conn, "desk_slug", None):
        # All desks share a filename. Do not reuse another desk's catalogue.
        return {key: cut_descriptor(data) for key, data in conn.ordered_cut_tasks()}
    try:
        db_row = conn.execute("PRAGMA database_list").fetchone()
        db_file = str(db_row[2] or "") if db_row else ""
    except Exception:
        db_file = ""
    if not db_file:
        return {key: cut_descriptor(data) for key, data in conn.execute("SELECT id,descriptor FROM cut_tasks")}
    count, max_rowid = conn.execute("SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM cut_tasks").fetchone()
    flags_sig = (
        id(CUT_CLAIMS_CLOSED),
        id(TWIN_PRIME_CUT_CLAIMS_CLOSED),
        id(FAILING_CUT_CLAIMS_CLOSED),
        id(STALLED_CUT_CLAIMS_CLOSED),
        id(CUT_CLAIMS_EXPLICIT),
        id(TWIN_PRIME_CUT_CLAIMS_EXPLICIT),
    )
    now_mono = __import__("time").monotonic()
    with _CATALOGUE_CACHE_LOCK:
        cached = _CATALOGUE_CACHE.get(db_file)
        if cached and cached[0] > now_mono and cached[1] == count and cached[2] == max_rowid and cached[3] == flags_sig:
            return cached[4]
    parsed = {key: cut_descriptor(data) for key, data in conn.execute("SELECT id,descriptor FROM cut_tasks")}
    with _CATALOGUE_CACHE_LOCK:
        _CATALOGUE_CACHE[db_file] = (now_mono + _CATALOGUE_CACHE_TTL, count, max_rowid, flags_sig, parsed)
    return parsed


def catalogue(conn, static):
    return {**static, **_cached_cut_tasks(conn)}


def validate_children(children):
    if (not isinstance(children, list) or not 2 <= len(children) <= 4
            or any(not isinstance(s, str) or not s.strip() or len(s) > 2000 for s in children)
            or len(set(children)) != len(children)):
        raise ValueError("Invalid kernel reduction premises")


def register(conn, parent, lease, children, gaps, slug, refuted, proved, descriptions=None):
    validate_children(children)
    if getattr(conn, "desk_slug", slug) != slug:
        raise ValueError("Cut belongs to a different desk")
    run = lease["run_id"]
    if conn.execute("SELECT 1 FROM reductions WHERE run=?", (run,)).fetchone():
        return
    if parent is None:
        conn.execute(
            "INSERT INTO reductions VALUES (?,?,?,?,?)",
            (run, lease["gap"], lease["target_module"], "surplus", "parent_removed"),
        )
        return
    live = conn.execute("SELECT count(*) FROM reductions WHERE parent=? AND state='live'",
                        (parent["id"],)).fetchone()[0]
    incoming, outgoing = live_depths(conn)
    parent_depth = max(parent.get("depth", 0), incoming.get(parent["id"], 0))
    reason = ("settled" if parent["id"] in proved or parent["id"] in refuted or parent.get("refutation")
              else cut_reason(parent, live, parent_depth))
    if parent["id"] in inactive_tasks(conn, gaps):
        reason = "cut_inactive"
    by_statement = {g["statement"]: g for g in gaps.values()}
    # Keep the checked implication, but do not issue another numerical instance.
    def numeric_pattern(statement):
        tokens = re.findall(r"\w+|[^\w\s]", statement)
        return tuple(None if t.isascii() and t.isdecimal() else t for t in tokens)

    new_patterns = {numeric_pattern(s) for s in children if s not in by_statement}
    new_patterns = {p for p in new_patterns if None in p}
    if not reason and new_patterns:
        seen = set()
        for statement in dict.fromkeys([*children, *by_statement]):
            pattern = numeric_pattern(statement)
            if pattern in new_patterns:
                if pattern in seen:
                    reason = "numeric_instance_series"
                    break
                seen.add(pattern)

    forbidden = {key for key, in conn.execute("""
        WITH RECURSIVE ancestors(gap) AS (
          SELECT ? UNION SELECT r.parent FROM ancestors a
          JOIN cut_premises p ON p.child=a.gap JOIN reductions r ON r.run=p.run
        ) SELECT gap FROM ancestors""", (parent["id"],))}
    tasks = []
    for pos, statement in enumerate(children, 1):
        key = digest(slug + "\n" + statement)[:24]
        child = by_statement.get(statement)
        if child is None:
            child_id = f"L-{slug}-cut-{key}"
            if child_id in gaps:
                raise ValueError("Frozen child ID collides with an existing task")
            wording = descriptions[pos - 1] if descriptions else None
            child = target({
                "id": child_id, "statement": statement, "imports": parent.get("imports", []),
                "plain_statement": wording or {
                    "zh": f"{parent['id']} 的拆题前提 {pos}/{len(children)}",
                    "en": f"Premise {pos}/{len(children)} of a cut of {parent['id']}",
                },
                "program": parent.get("program", "foundation"), "track": parent.get("track"),
                "route_parent": parent.get("route_parent", parent["id"]),
                "cut_origin": {"run": run, "pr": lease["pr"], "head": lease["head"],
                               "position": pos, "contributor_wording": bool(wording)},
                "reductions": True, "depth": parent_depth + 1,
            }, "Conjectures.Cuts.Task" + key)
        if child["id"] in forbidden:
            reason = "cyclic_cut"
        elif not reason and parent_depth + 1 + outgoing.get(child["id"], 0) > MAX_DEPTH:
            reason = "cut_depth_limit"
        tasks.append(child)
    existing = conn.execute(
        "SELECT run FROM reductions WHERE parent=? AND state='live'", (parent["id"],))
    ids = sorted(task["id"] for task in tasks)
    for old_run, in existing:
        if ids == sorted(row[0] for row in conn.execute("SELECT child FROM cut_premises WHERE run=?", (old_run,))):
            reason = "duplicate_cut"
            break
    state = "surplus" if reason else "live"
    if not reason and any(t["id"] in refuted or t.get("refutation", {}).get("status") == "verified" for t in tasks):
        state = "refuted"
        reason = "premise_refuted"
    conn.execute("INSERT INTO reductions VALUES (?,?,?,?,?)",
                 (run, parent["id"], lease["target_module"], state, reason))
    if reason:
        return
    for pos, task in enumerate(tasks):
        if task["id"] not in gaps:
            conn.execute("INSERT INTO goldbach_task_openings VALUES (?,?)", (task["id"], lease["finished_at"]))
            conn.execute("INSERT INTO cut_tasks VALUES (?,?)",
                         (task["id"], json.dumps(task, ensure_ascii=False)))
            if getattr(conn, "desk_slug", None):
                conn.bind_cut(task["id"], digest(task["statement"]))
        conn.execute("INSERT INTO cut_premises VALUES (?,?,?)", (run, pos, task["id"]))


def refutations(conn):
    return {gap: {"status": "verified", "pr": pr, "head": head, "run_id": run, "handle": handle, "module": module}
            for gap, pr, head, run, handle, module in conn.execute("""
                SELECT gap, pr, head, run_id, handle, target_module FROM goldbach_leases
                WHERE kind='refute' AND verdict='ACCEPTED' ORDER BY run_id DESC""")}


# The initial adoption is durable even if a later refutation closes the cut.
# Unadopted attempts never have published premises.
AWARDED_CUTS = """
    FROM reductions AS r
    JOIN goldbach_leases AS l ON l.run_id = r.run
    WHERE l.kind = 'cut' AND l.verdict = 'ACCEPTED' AND r.reason IS NULL
      AND EXISTS (SELECT 1 FROM cut_premises AS p WHERE p.run = r.run)
"""


def public_records(conn, parent_id=None):
    records = {}
    where = "WHERE r.parent=?" if parent_id is not None else ""
    params = (parent_id,) if parent_id is not None else ()
    for run, parent, state, reason, handle, pr, head, child in conn.execute(f"""
        SELECT r.run,r.parent,r.state,r.reason,l.handle,l.pr,l.head,p.child
        FROM reductions r JOIN goldbach_leases l ON l.run_id=r.run
        LEFT JOIN cut_premises p ON p.run=r.run
        {where} ORDER BY r.run,p.position""", params):
        cut = records.setdefault(parent, {}).setdefault(run, {
            "run_id": run, "status": state, "reason": reason, "handle": handle,
            "pr": pr, "head": head, "children": [],
        })
        if child is not None:
            cut["children"].append(child)
            if reason is None:
                cut["points"] = CREDIT_POINTS
    return {gap: list(cuts.values()) for gap, cuts in records.items()}


def assembly_plans(conn, gaps, after=0):
    """Freeze the exact accepted modules for each complete alternative, in binder order."""
    live = {}
    for run, parent, child in conn.execute("""
            SELECT r.run,r.parent,p.child FROM reductions r JOIN cut_premises p ON p.run=r.run
            WHERE r.state='live' AND r.run>? ORDER BY r.run,p.position""", (after,)):
        live.setdefault((run, parent), []).append(child)
    if not live:
        return
    gaps = catalogue(conn, gaps)

    def evidence(record_row, gap):
        if record_row is None:
            return None
        record, handle, pr, head = record_row
        module = record.get("module") or gaps[gap].get("module")
        sha = next((item["sha256"] for item in record["manifest"]["rests_on"] if item["module"] == module), None)
        if sha:
            return dict(gap=gap, run=record["run_id"], module=module, sha256=sha,
                        handle=handle, pr=pr, head=head or record.get("head_sha"))

    # Both subqueries are independent of verdicts. Even without a JSON index, read
    # the desk's verdicts once, with a fixed bind count for arbitrarily many gaps.
    scope = """
        WITH live_runs AS (SELECT run,parent FROM reductions WHERE state='live' AND run>?),
        needed AS (SELECT parent AS gap FROM live_runs UNION
                   SELECT child FROM cut_premises WHERE run IN (SELECT run FROM live_runs))
    """
    certificates = dict(conn.execute(scope + """
        SELECT gap,certificate FROM assembled_proofs WHERE gap IN (SELECT gap FROM needed)
    """, (after,)))
    cuts, ordinary = {}, {}
    for run, body, handle, pr, head in conn.execute(scope + """
            SELECT v.run_id,v.body,l.handle,l.pr,l.head FROM verdicts v
            LEFT JOIN goldbach_leases l ON l.run_id=v.run_id
            WHERE json_extract(CAST(v.body AS TEXT),'$.verdict')='ACCEPTED'
              AND (v.run_id IN (SELECT run FROM live_runs)
                   OR (json_extract(CAST(v.body AS TEXT),'$.lemma_id') IN (SELECT gap FROM needed)
                       AND coalesce(json_extract(CAST(v.body AS TEXT),'$.kind'),'prove')='prove'))
            ORDER BY v.run_id,v.attempt""", (after,)):
        record = json.loads(body)
        row = (record, handle, pr, head)
        # Preserve the first accepted attempt per cut and earliest prove per gap.
        cuts.setdefault(run, row)
        if record.get("kind") in (None, "prove"):
            ordinary.setdefault(record.get("lemma_id"), row)
    resolved = {}

    def child_proof(gap):
        if gap not in resolved:
            resolved[gap] = (json.loads(certificates[gap])["proof"] if gap in certificates else
                             evidence(ordinary.get(gap), gap))
        return resolved[gap]

    inactive = inactive_tasks(conn, gaps)
    for (run, parent), children in live.items():
        if parent in inactive or parent not in gaps or gaps[parent].get("refutation") or child_proof(parent):
            continue
        if any(child not in gaps or gaps[child].get("refutation") for child in children):
            continue
        premises = [child_proof(child) for child in children]
        if all(premises):
            cut = evidence(cuts.get(run), parent)
            if cut:
                yield {"parent": parent, "run": run, "statement": gaps[parent]["statement"],
                       "proof": {**cut, "premises": premises}}


def plan_hash(plan):
    return digest(json.dumps(plan, sort_keys=True, separators=(",", ":")))


def complete(conn, desk, result):
    """Compare the worker's pinned plan again inside the transaction recording completion."""
    run, parent = result["run"], result["parent"]
    if type(run) is not int or run <= 0 or not isinstance(result["plan_hash"], str):
        raise ValueError("Invalid assembly receipt")
    existing = conn.execute("SELECT certificate FROM assembled_proofs WHERE gap=?", (parent,)).fetchone()
    if existing:
        return json.loads(existing[0])["plan_hash"] == result["plan_hash"]
    plan = next((p for p in assembly_plans(conn, desk.gaps, run - 1) if p["run"] == run), None)
    if not plan or plan_hash(plan) != result["plan_hash"]:
        return False
    module = "Conjectures.Cuts.Assembly" + result["plan_hash"][:24]
    source, manifest = result["source"], result["manifest"]
    if not isinstance(source, str) or not isinstance(manifest, dict):
        raise ValueError("Missing assembly source or manifest")
    if not any(m["module"] == module and m["sha256"] == digest(source) for m in manifest["rests_on"]):
        raise ValueError("Missing checked assembly source")
    cert = {**result, "proof": plan["proof"], "module": module, "statement_sha256": digest(plan["statement"])}
    conn.execute("INSERT INTO assembled_proofs VALUES (?,?,?)", (parent, run, json.dumps(cert)))
    conn.execute("UPDATE reductions SET state='completed' WHERE run=?", (run,))
    desk.settle(conn, parent, "prove", int(time.time()))
    return True
