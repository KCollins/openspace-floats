# openspace-rafos
Visualization and spatial sonification of RAFOS float data in OpenSpace. This is a work in progress. Issues and pull requests are encouraged.

## Visualization in OpenSpace
### Getting Started
 - [ ] Verify that your computer hardware meets OpenSpace's [requirements](https://docs.openspaceproject.com/releases-v0.20/getting-started/hardware-requirements.html)
 - [ ] Install OpenSpace per instructions here: https://docs.openspaceproject.com/releases-v0.20/getting-started/getting-started/index.html
 - [ ] Run the Getting Started tour.
 - [ ] Join the OpenSpace Slack (cf. www.openspaceproject.com), particularly the #p-oceanography and #sonification channels, to get questions addressed promptly.

 ### RAFOS Profile
 This repository includes an OpenSpace profile that is set up to make visualization of oceanographic data easier: it includes a current GEBCO bathymetry layer and turns off Earth's atmosphere and night layers, among other things. Note that it does *not* include the float assets themselves. To visualize the floats, follow these steps:
 - [ ] Download RAFOS.profile to your OpenSpace folder. Place it in the user/data/profiles directory.
 - [ ] In the OpenSpace launcher, select RAFOS from the custom profile list.
 - [ ] Drag and drop the .asset and .keyframes files from the Assets/ folder in this repo. These may take a few minutes to load; consider loading them one float at a time.
 ...or you can move the Asset folder to your data/asset directory under "RAFOS" and run the RAFOS-Sonification profile.

## Sonification in OpenSpace
### Sonification Setup
 - [ ] Install Supercollider and required VST plugins, following the instructions here: https://docs.openspaceproject.com/latest/building-content/modules/telemetry/sonification.html#ambisonics
  - [ ] Test [OpenSpace sonification examples](https://docs.openspaceproject.com/latest/building-content/modules/telemetry/sonification.html#sonifications-provided-by-openspace)
  - [ ] Test Supercollider sound output with this test script:
```
(
s.boot;
 SinOsc.ar(440, 0, 0.2) }.play;
)(
// To run this example, click the next line of code and press CTRL + ENTER on the keyboard
// When finished, press CTRL + . on you keyboard simultaneously to stop the sonification
{ SinOsc.ar(freq: 440, mul: 0.2) }.play;
)
```

### Spatial Audification in OpenSpace
 - [ ] Move all assets in Assets folder of this repo to data/assets/RAFOS. 
 - [ ] Run RAFOS-Sonification profile.
 - [ ] Drag-and-drop node asset.
 - [ ] Run matching Supercollider file (there are a couple of options. All will make noise; at the time of writing, none of them do so usefully.)


### MIDI Control
 - [ ] Plug in a MIDI controller and turn it on. (I like the [Synido C16](https://www.synido.com/collections/midi-controllers/products/synido-tempopad-c16-midi-controller-beat-maker-midi-pad))
 - [ ] Navigate to https://kcollins.github.io/openspace-scripts/OpenSpace%20MIDI%20mapping/ , give your browser permission to control MIDI devices, and verify MIDI is connected by hitting "MIDI Channel Detect"
 - [ ] Map MIDI controls according to your preferences. (\TODO: Provide MIDI profile for C16.)

## 3D Printed Digital Elevation Models
This repository also contains a procedure for creating bathymetric STLs in QGIS. See the [3D_Printing README](3D_Printing/README.md) for more information.

__________________________________________________________________
## Acknowledgments
Data courtesy of [Bower Lab](https://www2.whoi.edu/site/bower-lab/), WHOI.
"Oceanographic Argo Profiling Float" (https://skfb.ly/pyQYO) by gerardllorach is licensed under Creative Commons Attribution (http://creativecommons.org/licenses/by/4.0/).
