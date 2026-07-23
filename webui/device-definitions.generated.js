window.JOYTYPE_DEVICE_DEFINITION_CONTRACT = {
  "version": 1,
  "definitions": [
    {
      "family": {
        "family_id": "nintendo.joycon.left",
        "display_name": "Joy-Con (L)",
        "layout_id": "joycon-l",
        "controls": [
          "MINUS",
          "L3",
          "CAPTURE",
          "UP",
          "DOWN",
          "LEFT",
          "RIGHT",
          "LEFT_SL",
          "LEFT_SR",
          "L",
          "ZL"
        ],
        "capabilities": [
          "haptic.click"
        ]
      },
      "presentation": {
        "title": "JOY-CON L",
        "defaultButton": "LEFT_SL",
        "images": {
          "3d": "img/model_3d.webp?v=joycon-detail-4",
          "top": "img/model_top.webp?v=joycon-r-2"
        },
        "buttons": {
          "STICK": {
            "num": "01",
            "name": "STICK",
            "group": "FACE · STICK",
            "view": "3d",
            "fixed": true
          },
          "MINUS": {
            "num": "02",
            "name": "MINUS",
            "group": "FACE · MINUS",
            "view": "3d"
          },
          "UP": {
            "num": "03",
            "name": "UP",
            "group": "FACE · D-PAD",
            "view": "3d"
          },
          "DOWN": {
            "num": "04",
            "name": "DOWN",
            "group": "FACE · D-PAD",
            "view": "3d"
          },
          "LEFT": {
            "num": "05",
            "name": "LEFT",
            "group": "FACE · D-PAD",
            "view": "3d"
          },
          "RIGHT": {
            "num": "06",
            "name": "RIGHT",
            "group": "FACE · D-PAD",
            "view": "3d"
          },
          "CAPTURE": {
            "num": "07",
            "name": "CAPTURE",
            "group": "FACE · CAPTURE",
            "view": "3d"
          },
          "LEFT_SL": {
            "num": "08",
            "name": "SL",
            "group": "RAIL · SL",
            "view": "3d"
          },
          "LEFT_SR": {
            "num": "09",
            "name": "SR",
            "group": "RAIL · SR",
            "view": "3d"
          },
          "L": {
            "num": "10",
            "name": "L",
            "group": "TOP · L",
            "view": "top"
          },
          "ZL": {
            "num": "11",
            "name": "ZL",
            "group": "TOP · ZL",
            "view": "top"
          }
        },
        "hotspots": {
          "3d": {
            "STICK": [
              35,
              30
            ],
            "MINUS": [
              56,
              15
            ],
            "UP": [
              40,
              49
            ],
            "DOWN": [
              40,
              63
            ],
            "LEFT": [
              32,
              57
            ],
            "RIGHT": [
              48,
              57
            ],
            "CAPTURE": [
              48,
              74
            ],
            "LEFT_SL": [
              86,
              31
            ],
            "LEFT_SR": [
              86,
              61
            ]
          },
          "top": {
            "L": [
              69,
              57
            ],
            "ZL": [
              30,
              20
            ]
          }
        }
      }
    },
    {
      "family": {
        "family_id": "nintendo.joycon.right",
        "display_name": "Joy-Con (R)",
        "layout_id": "joycon-r",
        "controls": [
          "A",
          "B",
          "X",
          "Y",
          "PLUS",
          "R3",
          "HOME",
          "RIGHT_SL",
          "RIGHT_SR",
          "R",
          "ZR"
        ],
        "capabilities": [
          "haptic.click"
        ]
      },
      "presentation": {
        "title": "JOY-CON R",
        "defaultButton": "PLUS",
        "images": {
          "3d": "img/model_3d_r.webp?v=joycon-detail-4",
          "top": "img/model_top_r.webp?v=joycon-r-2"
        },
        "buttons": {
          "STICK": {
            "num": "01",
            "name": "STICK",
            "group": "FACE · STICK",
            "view": "3d",
            "fixed": true
          },
          "PLUS": {
            "num": "02",
            "name": "PLUS",
            "group": "FACE · PLUS",
            "view": "3d"
          },
          "X": {
            "num": "03",
            "name": "X",
            "group": "FACE · BUTTONS",
            "view": "3d"
          },
          "B": {
            "num": "04",
            "name": "B",
            "group": "FACE · BUTTONS",
            "view": "3d"
          },
          "Y": {
            "num": "05",
            "name": "Y",
            "group": "FACE · BUTTONS",
            "view": "3d"
          },
          "A": {
            "num": "06",
            "name": "A",
            "group": "FACE · BUTTONS",
            "view": "3d"
          },
          "HOME": {
            "num": "07",
            "name": "HOME",
            "group": "FACE · HOME",
            "view": "3d"
          },
          "RIGHT_SL": {
            "num": "08",
            "name": "SL",
            "group": "RAIL · SL",
            "view": "3d"
          },
          "RIGHT_SR": {
            "num": "09",
            "name": "SR",
            "group": "RAIL · SR",
            "view": "3d"
          },
          "R": {
            "num": "10",
            "name": "R",
            "group": "TOP · R",
            "view": "top"
          },
          "ZR": {
            "num": "11",
            "name": "ZR",
            "group": "TOP · ZR",
            "view": "top"
          }
        },
        "hotspots": {
          "3d": {
            "STICK": [
              50,
              58
            ],
            "PLUS": [
              40,
              15
            ],
            "X": [
              65,
              26
            ],
            "B": [
              64,
              42
            ],
            "Y": [
              46,
              34
            ],
            "A": [
              81,
              34
            ],
            "HOME": [
              42,
              79
            ],
            "RIGHT_SL": [
              15,
              30
            ],
            "RIGHT_SR": [
              15,
              66
            ]
          },
          "top": {
            "R": [
              50,
              52
            ],
            "ZR": [
              50,
              18
            ]
          }
        }
      }
    },
    {
      "family": {
        "family_id": "iine.gamebrick.mini",
        "display_name": "IINE Gamebrick Mini",
        "layout_id": "iine-mini",
        "controls": [
          "A",
          "B",
          "UP",
          "DOWN",
          "LEFT",
          "RIGHT"
        ],
        "capabilities": []
      },
      "presentation": {
        "title": "IINE MINI",
        "defaultButton": "A",
        "images": {
          "3d": "img/model_iine_mini.webp?v=imagegen-1"
        },
        "buttons": {
          "A": {
            "num": "01",
            "name": "A",
            "group": "FACE · BUTTON",
            "view": "3d"
          },
          "B": {
            "num": "02",
            "name": "B",
            "group": "FACE · BUTTON",
            "view": "3d"
          },
          "UP": {
            "num": "03",
            "name": "UP",
            "group": "FACE · D-PAD",
            "view": "3d"
          },
          "DOWN": {
            "num": "04",
            "name": "DOWN",
            "group": "FACE · D-PAD",
            "view": "3d"
          },
          "LEFT": {
            "num": "05",
            "name": "LEFT",
            "group": "FACE · D-PAD",
            "view": "3d"
          },
          "RIGHT": {
            "num": "06",
            "name": "RIGHT",
            "group": "FACE · D-PAD",
            "view": "3d"
          }
        },
        "hotspots": {
          "3d": {
            "A": [
              73,
              32
            ],
            "B": [
              73,
              67
            ],
            "UP": [
              34,
              30
            ],
            "DOWN": [
              34,
              70
            ],
            "LEFT": [
              21,
              50
            ],
            "RIGHT": [
              50,
              50
            ]
          }
        },
        "viewLabels": {
          "3d": "Front view"
        }
      }
    }
  ]
};
