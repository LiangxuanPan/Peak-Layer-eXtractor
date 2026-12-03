import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import seaborn as sns
import pybaselines
import math
import re
import warnings
from scipy.signal import find_peaks, peak_widths
from scipy import special
import lmfit

plt.rcParams.update(plt.rcParamsDefault)
plt.rcParams["font.family"] = "Arial"
sns.set(font_scale=2)
sns.set_style("white")



def make_entry(filename, metadata): 
    """
    Imports a chromatograph into a pandas dataframe 
    Inputs: 
        filename: text 
        path to file directory containing chromatographic trace 
        meatadata: Dictionary 
        Relevant variable names and values about sample (genotype, background, replicate sample name)
    
    
    Outputs: 
        An list of dictionaries 
        Each line is a step in the hplc trace 
    """
    csv=pd.read_csv(filename,skiprows=range(0, 42),sep="\t")
    hplc=[]
    #iterates through the rows of the CSV and adds a dictionary entry for that time point 
    for row in csv.itertuples():
        val=''
        if isinstance(row[3],str):
            val=float(row[3].replace(',',''))
            
        else: 
            val=row[3]
        trace_dict={"Time":row[1],"Value":val}
        for key in metadata: 
            trace_dict[key]=metadata[key]
        hplc.append(trace_dict)
    return hplc 

def is_mzml(filename) -> bool:
    """True when the path points at an mzML file (case insensitive)."""
    name = str(filename).lower()
    return name.endswith((".mzml", ".mzml.gz"))


# The compound-name table the readers below consult, or None.  The GUI sets
# it when the user opens a Waters/Thermo compound table, so list_mzml_traces
# and read_mzml_traces agree on the labels without every caller passing it.
_COMPOUND_TABLE = None


def set_compound_table(table) -> None:
    """Name vendor transitions from a compound_names.CompoundTable, or None."""
    global _COMPOUND_TABLE
    _COMPOUND_TABLE = table


def _target_mz(chromatogram, part):
    """Isolation-window target of a chromatogram precursor/product."""
    try:
        value = chromatogram[part][0]['isolationWindow']['isolation window target m/z']
    except (KeyError, IndexError, TypeError):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _label_mz(chromatogram_id):
    """
    Q1/Q3 written into the chromatogram id, used when the mzML carries no
    isolation windows.  Waters writes "Q1=136.08 Q3=91.7"; Thermo writes
    "- SRM SIC 269,144.9".
    """
    match = re.search(
        r'Q1\s*[=:]\s*(\d+(?:\.\d+)?)\s+Q3\s*[=:]\s*(\d+(?:\.\d+)?)',
        chromatogram_id,
    )
    if match:
        return float(match.group(1)), float(match.group(2))
    match = re.search(
        r'(?:SRM|MRM).*?(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)',
        chromatogram_id,
        re.IGNORECASE,
    )
    if match:
        return float(match.group(1)), float(match.group(2))
    return None, None


def _chromatogram_polarity(chromatogram, chromatogram_id):
    """Polarity of a chromatogram, when the vendor recorded it."""
    if chromatogram.get('negative scan') is not None:
        return 'negative'
    if chromatogram.get('positive scan') is not None:
        return 'positive'
    # Thermo marks the scan mode at the front of the id ("- SRM SIC ...")
    match = re.match(r'\s*([-+])', chromatogram_id)
    if match:
        return 'negative' if match.group(1) == '-' else 'positive'
    return None


def _chromatogram_label(chromatogram) -> str:
    """
    Readable name for an mzML chromatogram.

    AB SCIEX ids carry the compound name and the transition m/z values, e.g.
    "Q1=212.2 Q3=110.1 ... name=His(1)", so the name is taken from the id.
    Waters and Thermo ids only carry the m/z ("Q1=136.08 Q3=91.7",
    "- SRM SIC 269,144.9"); their compounds come from the active
    compound-name table when one is loaded.
    """
    chromatogram_id = str(chromatogram.get('id') or '')
    # the compound name is the last field of vendor ids, so keep spaces in it
    match = re.search(r'name=(.+)$', chromatogram_id)
    name = match.group(1).strip() if match else None

    precursor_mz = _target_mz(chromatogram, 'precursor')
    product_mz = _target_mz(chromatogram, 'product')
    if precursor_mz is None or product_mz is None:
        id_precursor, id_product = _label_mz(chromatogram_id)
        if precursor_mz is None:
            precursor_mz = id_precursor
        if product_mz is None:
            product_mz = id_product

    # An AB SCIEX id names its compound ("name=His(1)"), and that name wins.
    # Waters and Thermo ids name only the m/z; the table supplies the name.
    table = _COMPOUND_TABLE
    if name is None and table is not None:
        compound = table.name_for(
            precursor_mz, product_mz,
            polarity=_chromatogram_polarity(chromatogram, chromatogram_id),
        )
        if compound:
            name = compound
    if name is None:
        name = chromatogram_id
    name = _ascii_parentheses(name)

    if precursor_mz is not None and product_mz is not None:
        return f"{name} (Q1 {precursor_mz:g} > Q3 {product_mz:g})"
    return name


# the transition a label carries after its compound name
_TRANSITION_SUFFIX = re.compile(r'\s*\(Q1 ([^()]+) > Q3 ([^()]+)\)$')


def _ascii_parentheses(text) -> str:
    """Display names always use ASCII brackets, never full-width ones."""
    return str(text).replace("（", "(").replace("）", ")")


def trace_compound_name(label) -> str:
    """
    The compound name of a chromatogram label.

    ``_chromatogram_label`` ends every label with its transition, e.g.
    "E2 (Q1 271 > Q3 182.65)" or "His(1) (Q1 212.2 > Q3 110.1)".  Method
    components are named after the compound alone, so that suffix is dropped;
    a label without one is returned unchanged.  Full-width brackets in a
    vendor name are shown as ASCII "(" and ")".
    """
    label = _ascii_parentheses(label)
    return _TRANSITION_SUFFIX.sub('', label).strip() or label


def component_name(label) -> str:
    """
    Name for a method component.

    A compound table is optional: when one has been uploaded the component is
    named after its compound ("E2"), while without one the chromatogram label
    is kept as the vendor wrote it (with parentheses normalised to ASCII).
    """
    label = _ascii_parentheses(label)
    if _COMPOUND_TABLE is None:
        return label
    return trace_compound_name(label)


def _scan_time_minutes(spectrum):
    """Retention time of a spectrum in minutes, or None when unavailable."""
    try:
        scan_time = spectrum['scanList']['scan'][0]['scan start time']
    except (KeyError, IndexError, TypeError):
        return None
    # pyteomics keeps the unit on the value; mzML stores it as minute or second
    if 'second' in str(getattr(scan_time, 'unit_info', 'minute')).lower():
        return float(scan_time) / 60.0
    return float(scan_time)


def _read_mzml_tic(filename):
    """Builds a TIC trace from the MS1 spectra of files that store no chromatograms."""
    from pyteomics import mzml as pymzml

    times, intensities = [], []
    with pymzml.MzML(filename) as reader:
        for spectrum in reader:
            if spectrum.get('ms level') != 1:
                continue
            minutes = _scan_time_minutes(spectrum)
            intensity = spectrum.get('intensity array')
            if minutes is None or intensity is None or len(intensity) == 0:
                continue
            times.append(minutes)
            intensities.append(float(np.sum(intensity)))
    if not times:
        return []

    order = np.argsort(times)
    return [("TIC", np.asarray(times)[order], np.asarray(intensities)[order])]


def read_mzml_traces(filename):
    """
    Reads the chromatograms stored in an mzML file.
    Inputs:
        filename: text
        path to an mzML (or mzML.gz) file
    Outputs:
        list of (label, time in minutes, intensity) tuples
        TIC and base peak chromatograms are listed first, then vendor
        chromatograms (e.g. the MRM transitions of an SRM method).
        Files that only contain spectra get a TIC built from their MS1 scans.
    """
    try:
        from pyteomics import mzml as pymzml
    except ImportError as exc:
        raise ImportError(
            "Reading mzML files requires pyteomics (plus pynumpress for "
            "Numpress-compressed data): pip install pyteomics pynumpress"
        ) from exc

    traces = []
    with pymzml.MzML(filename) as reader, warnings.catch_warnings():
        # files without an index make pyteomics warn about a non-indexed iterator
        warnings.filterwarnings("ignore", message="Non-indexed iterator created")
        for chromatogram in reader.iterfind('chromatogram'):
            times = chromatogram.get('time array')
            intensities = chromatogram.get('intensity array')
            if times is None or intensities is None or len(times) == 0:
                continue
            # mzML retention time arrays are in minutes, like the txt export
            traces.append((_chromatogram_label(chromatogram),
                           np.asarray(times, dtype=float),
                           np.asarray(intensities, dtype=float)))

    if not traces:
        return _read_mzml_tic(filename)

    # sort is stable, so TIC/BPC lead while every other trace keeps file order
    priority = {'TIC': 0, 'BPC': 1}
    traces.sort(key=lambda trace: priority.get(trace[0], 2))
    return traces


def list_mzml_traces(filename):
    """
    Labels of the chromatograms in an mzML file, in the same order as
    read_mzml_traces(): (label, index) pairs, TIC and BPC first.
    Used to let the user pick a compound/transition before loading the arrays.
    Files without chromatograms return the TIC that will be built from MS1.
    """
    try:
        from pyteomics import mzml as pymzml
    except ImportError as exc:
        raise ImportError(
            "Reading mzML files requires pyteomics (plus pynumpress for "
            "Numpress-compressed data): pip install pyteomics pynumpress"
        ) from exc

    labels = []
    with pymzml.MzML(filename) as reader, warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Non-indexed iterator created")
        for chromatogram in reader.iterfind('chromatogram'):
            times = chromatogram.get('time array')
            intensities = chromatogram.get('intensity array')
            if times is None or intensities is None or len(times) == 0:
                continue
            labels.append(_chromatogram_label(chromatogram))

    if not labels:
        return [("TIC", 0)]

    # keep the ordering identical to read_mzml_traces so the index selects
    # exactly the trace shown in the browser
    priority = {'TIC': 0, 'BPC': 1}
    labels.sort(key=lambda label: priority.get(label, 2))
    return [(label, index) for index, label in enumerate(labels)]


def typical_peak_width(data, prominence_fraction=0.05, height_fraction=0.05,
                       prominence_share=0.25) -> float:
    """
    Half-height width of the narrowest real peak in a chromatogram, in samples
    Inputs:
        data: numpy array
        chromatographic signal
        prominence_fraction: float
        A peak must stand out from its neighbours by this fraction of the tallest point to count
        height_fraction: float
        A peak must reach this fraction of the tallest point to count. Without a
        height floor the noise spikes of a rough trace are counted as peaks and
        the width estimate collapses to one or two samples, which switches the
        smoothing off exactly where it is needed.
        prominence_share: float
        Only peaks whose prominence is at least this fraction of the strongest
        peak are used. Noise peaks are numerous but weak; leaving them in the
        statistic lets them dominate it on a rough trace.
    Outputs:
        float, width in number of samples (1.0 if no peak is found)

    The narrowest rather than the median real peak: one smoothing window is
    shared by every peak in the trace, and a window wider than the sharpest
    peak flattens it. Under-smoothing a broad peak costs little, while
    over-smoothing a narrow one changes its area.
    """
    values = np.asarray(data, dtype=float)
    if not np.all(np.isfinite(values)):
        # a stray gap would make find_peaks raise; the width estimate does not need it
        values = np.nan_to_num(values)
    if values.size < 3 or np.max(values) <= 0:
        return 1.0
    tallest = float(np.max(values))
    try:
        peaks, properties = find_peaks(
            values,
            prominence=prominence_fraction * tallest,
            height=height_fraction * tallest,
        )
        if len(peaks) == 0:
            return 1.0
        widths = peak_widths(values, peaks, rel_height=0.5)[0]
        prominences = properties["prominences"]
    except (ValueError, IndexError):
        return 1.0
    usable = np.isfinite(widths) & (widths > 0) & np.isfinite(prominences)
    widths, prominences = widths[usable], prominences[usable]
    if widths.size == 0:
        return 1.0
    strong = prominences >= prominence_share * np.max(prominences)
    if not np.any(strong):
        strong = np.ones_like(prominences, dtype=bool)
    return float(np.min(widths[strong]))


def smoothing_from_peak_width(data, fraction=0.2, min_samples=1, max_samples=20) -> int:
    """
    Moving average window (in samples) scaled to how wide the peaks actually are
    A fixed window is a fixed number of samples, so on a high sampling rate
    instrument (30-40 Hz) it can be many times wider than the peaks themselves
    and flatten them. Deriving the window from the peak width keeps the
    smoothing proportional on both slow HPLC exports and fast mzML traces.
    Inputs:
        data: numpy array
        chromatographic signal
        fraction: float
        Window size as a fraction of the narrowest real peak width
        min_samples: int
        Smallest window allowed (1 disables the moving average)
        max_samples: int
        Largest window before the adjustment to an odd number of samples
    Outputs:
        int, odd number of samples to average (1 disables the moving average)
    """
    window = int(round(fraction * typical_peak_width(data)))
    window = int(np.clip(window, min_samples, max_samples))
    if window > 1 and window % 2 == 0:
        # an odd window is centred on its sample; an even one moves the whole
        # trace by half a sample
        window += 1
    return window


def _local_step(diffs, index, fallback) -> float:
    """Median sample spacing around one peak, in the units of the time axis."""
    low = max(0, int(index) - 6)
    high = min(diffs.size, int(index) + 6)
    window = diffs[low:high]
    window = window[np.isfinite(window) & (window > 0)]
    return float(np.median(window)) if window.size else fallback


def suggest_fit_limits(x, signal, peak_times) -> dict:
    """
    Starting values and bounds for the exponential gaussian fit, taken from the trace
    Sigma and gamma are both in the units of the time axis, so they can be
    estimated from the width of the peaks that were actually found instead of
    being fixed guesses. Fixed guesses are what makes a fit fail on narrow
    peaks: a sigma range meant for broad HPLC peaks cannot describe a peak
    that is one or two samples wide.
    Inputs:
        x: array of times
        signal: array of denoised signal on the same time axis
        peak_times: locations of the identified peaks
    Outputs:
        dict of keyword arguments for model_n_expgaus
    """
    limits = dict(sigma_min=0.01, sigma_max=1, sigma_center=0.1,
                  gamma_min=0.1, gamma_max=5, gamma_center=1, peak_variation=0.1)
    times = np.asarray(x, dtype=float)
    values = np.asarray(signal, dtype=float)
    peaks = np.asarray(peak_times, dtype=float)
    if times.size < 2 or peaks.size == 0:
        return limits
    diffs = np.diff(times)
    valid = diffs[np.isfinite(diffs) & (diffs > 0)]
    if valid.size == 0:
        return limits
    global_step = float(np.median(valid))
    idx = np.unique(np.clip(np.searchsorted(times, peaks), 0, values.size - 1))
    try:
        widths = peak_widths(values, idx, rel_height=0.5)[0]
    except (ValueError, IndexError):
        widths = np.array([])
    # the scan interval of an mzML trace can change by a large factor along the
    # run (dense scans in one part, sparse in another). A global median is then
    # wrong by that same factor, so each peak is converted with the spacing of
    # the samples around it.
    steps = np.array([_local_step(diffs, index, global_step) for index in idx])
    #widths are in samples; half height width / 2.355 is the sigma of a gaussian
    usable = np.isfinite(widths) & np.isfinite(steps) & (steps > 0)
    sigmas = np.maximum(widths[usable] * steps[usable] / 2.3548, steps[usable])
    sigmas = sigmas[np.isfinite(sigmas) & (sigmas > 0)]
    sigma = float(np.median(sigmas)) if sigmas.size else global_step
    gaps = np.diff(np.sort(peaks))
    #the center may move a little, but not far enough to reach a neighbouring peak
    variation = min(3 * sigma, gaps.min() / 2) if gaps.size else 3 * sigma
    limits.update(sigma_min=sigma / 5, sigma_max=sigma * 5, sigma_center=sigma,
                  gamma_min=sigma / 5, gamma_max=sigma * 5, gamma_center=sigma,
                  peak_variation=max(variation, sigma))
    return limits


def noise_level(signal) -> float | None:
    """
    Robust noise sigma of a baseline-corrected signal.

    The median absolute deviation is used instead of the standard deviation:
    peaks occupy only a small part of a chromatogram, so they do not move the
    median, while a standard deviation would be inflated by them.  A perfectly
    flat signal has no noise and returns None.
    """
    values = np.asarray(signal, dtype=float)
    values = values[np.isfinite(values)]
    if values.size < 3:
        return None
    centre = float(np.median(values))
    mad = float(np.median(np.abs(values - centre)))
    # 1.4826 makes the MAD a consistent estimate of sigma for normal noise
    sigma = 1.4826 * mad
    if sigma <= 0:
        sigma = float(np.std(values))
    return sigma if np.isfinite(sigma) and sigma > 0 else None


def remove_noise(data, lamba=1e10, smoothing=None):
    """
    Removes the baseline from a chromatographic trace and smooths it
    Inputs:
        data: numpy array with signal
        lamba (float): smoothing strength for the psalsa Whittaker baseline.
            1e10 is very stiff, so the baseline follows only slow drifts and
            not the peaks; smaller values follow a curved baseline more closely.
        smoothing (int or None): width of the moving average window in samples.
            None derives the window from the narrowest real peak in the trace;
            1 disables the moving average.

    Outputs:
        z numpy array with the baseline-subtracted, smoothed signal
    """
    data=np.asarray(data, dtype=float)
    baseline=pybaselines.whittaker.psalsa(data,lam=lamba)[0]
    z=data-baseline
    if smoothing is None:
        smoothing=smoothing_from_peak_width(z)
    smoothing=int(smoothing)
    if smoothing>1:
        if smoothing%2==0:
            # an odd window is centred on its sample; an even one shifts the trace
            smoothing+=1
        kernel=np.ones(smoothing)/smoothing
        # zero padding would pull the first and last samples towards zero;
        # repeating the edge values keeps every sample on the same scale
        padded=np.pad(z, smoothing//2, mode='edge')
        z=np.convolve(padded, kernel, mode='valid')
    return z
def bemg(x,amplitude,center,sigma,gamma):
    """Exponentially modified gaussian with area ``amplitude``.

    The closed form is exp(P)*erfc(z). Written that way the exponential
    overflows while the erfc underflows to zero on points far from the peak,
    and inf*0 gives nan: on a wide fit window lmfit then silently drops most
    of the points and fails ("the array returned by a function changed size").
    ``exp(P)*erfc(z) == exp(-d^2/(2 sigma^2))*erfcx(z)`` for z >= 0, so each
    branch below only multiplies bounded factors and the model stays finite.
    """
    x=np.asarray(x, dtype=float)
    shape=x.shape
    flat=np.atleast_1d(x)
    sign=math.copysign(1.0, gamma)
    scale=abs(gamma)
    sigma=abs(sigma)
    #distance follows the tail direction: positive on the exponential side
    distance=sign*(center-flat)
    z=(distance/sigma+sigma/scale)/math.sqrt(2.0)
    #each branch is evaluated only on the samples where it applies. A plain
    #np.where would also run erfcx on the far side of the peak, where it
    #overflows to inf while the exponential has already underflowed to 0, and
    #0*inf raises "invalid value encountered in multiply" for values that are
    #not part of the model at all.
    value=np.empty(z.shape, dtype=float)
    positive=z>=0
    value[positive]=(
        np.exp(-np.square(distance[positive])/(2*sigma*sigma))
        *special.erfcx(z[positive])
    )
    negative=~positive
    if np.any(negative):
        exp_term=np.exp(np.minimum(
            sigma*sigma/(2*scale*scale)+distance[negative]/scale, 700.0
        ))
        value[negative]=exp_term*special.erfc(z[negative])
    return (sign*amplitude/(2*scale)*value).reshape(shape)

def emg_area_per_height(sigma,gamma):
    """Area of an exponentially modified gaussian that is 1 high at ``center``.

    bemg takes the peak area as its amplitude, but the fits are constrained by
    the height of an identified peak, so the bounds on the amplitude have to
    be converted. erfcx keeps the conversion finite for every sigma/gamma where
    the plain exponential form would overflow.
    """
    u=abs(sigma)/(abs(gamma)*math.sqrt(2.0))
    return 2.0*abs(gamma)/special.erfcx(u)

def model_n_expgaus(x,y,number_peaks,peak_locations,peak_heights,gamma_min=0.1,gamma_max=2,gamma_center=1,peak_variation=0.1,
                    sigma_min=0.005,sigma_max=1,sigma_center=0.1,height_scale=0.01,height_scale_high=1.5):
    """
    Fits n expoential gaussians to chromatographic data and returns list of parameters and the area of each peak 
    Inputs:
        x: Time axis, list 
        y: CAD, FLD axis, list

        number_peaks: Number of peaks, int 
        peak_locations: locations of peaks along x axis, float 
        peak_heights: Value on y axis of each peak, float 
        
        gamma_min: float: 
            mimimum value of gamma for exponential gaussian fit (see lmfit documentation)
        gamma_max: float: 
            maximum value of gamma for exponential gaussian fit (see lmfit documentation)
        gamma_center: float: 
            initial guess of value of gamma for exponential gaussian fit (see lmfit documentation)
        peak_variation: float 
            max variation of center for exponential gaussian fits 
        sigma_min: float 
            min sigma for exponential gaussian fits 
        sigma_max: float 
            max sigma for exponential gaussian fits 
        sigma_center: float 
            guess for sigma for exponential gaussian fits 
        height_scale: float
            minimum amplitude for exponential gaussian fits, as a fraction of
            the area of a peak that is as high as the identified one
        height_scale_high: float
            maximum amplitude for exponential gaussian fits, as a fraction of
            the area of a peak that is as high as the identified one. Amplitude
            is an area (see bemg), so the value above 1 leaves room for the fit
            to keep the peak at the observed height when it needs to grow wider
    Outputs: Array of tuples (parameters, area). Tuples are define each peak, and each row in the array is an individual peak 
    
    
    Prints(optional): 
        Summary graphs 
        1. Peak identification 
        2. Intial Fit 
        3. Final Fit+ individual chromatographs 
    """
  
    #goes from max to min number of peaks, finds bic, removes smallest peak, repeat
    model=''
    if number_peaks<=0:
        return []
    #bemg is parameterised by area; the bounds are set from the height of each
    #identified peak converted with the width guesses used to start the fit
    area_per_height=emg_area_per_height(sigma_center,gamma_center)
    for n in range(0,number_peaks):
        gaus=lmfit.Model(bemg,prefix='p'+str(n)+"_")
        #addition of first model for first peak
        if model=='':
            model=gaus
            pars=gaus.make_params(prefix='p'+str(n)+"_")
            #peak locations can vary by 1 min 
            pars['p'+str(n)+'_center'].set(value=peak_locations[n],min=peak_locations[n]-peak_variation,max=peak_locations[n]+peak_variation)
            #sigma can only be so large and small 
            pars['p'+str(n)+'_sigma'].set(value=sigma_center, min=sigma_min,max=sigma_max)
            #amplitude can only be so small to be a real peak. See emg_area_per_height
            pars['p'+str(n)+'_amplitude'].set(value=peak_heights[n]*area_per_height*0.5, min=peak_heights[n]*area_per_height*height_scale,max=peak_heights[n]*area_per_height*height_scale_high)
            pars['p'+str(n)+'_gamma'].set(value=gamma_center,max=gamma_max,min=gamma_min)
        #all subsequent peaks
        else:
            model+=gaus
            pars.update(gaus.make_params(prefix='p'+str(n)+"_"))
            pars['p'+str(n)+'_center'].set(value=peak_locations[n],min=peak_locations[n]-peak_variation,max=peak_locations[n]+peak_variation)
            #sigma can only be so large and small 
            pars['p'+str(n)+'_sigma'].set(value=sigma_center, min=sigma_min,max=sigma_max)
            #amplitude can only be so small to be a real peak. See emg_area_per_height
            pars['p'+str(n)+'_amplitude'].set(value=peak_heights[n]*area_per_height*0.5, min=peak_heights[n]*area_per_height*height_scale,max=peak_heights[n]*area_per_height*height_scale_high)
            pars['p'+str(n)+'_gamma'].set(value=gamma_center,max=gamma_max,min=gamma_min)
    #Uses gradient descent to best fit model 
    try:
        # a bounded number of iterations keeps a pathological fit from
        # running for minutes; normal calibration peaks converge far below it
        out = model.fit(y, pars, x=x,nan_policy='omit', max_nfev=2000)
    except AttributeError:
        return None


    



    comps=out.eval_components(x=x)

    # Integrate each fitted component over the real time axis.  The model
    # works in minutes, while areas are reported in intensity × seconds, so
    # the x axis is converted before the numerical integration.
    seconds = np.asarray(x, dtype=float) * 60.0
    trapezoid = getattr(np, "trapezoid", None) or getattr(np, "trapz")

    #plots each peak
    areas=[]
    for n in range(0,number_peaks):
        component = comps.get('p'+str(n)+"_")
        if component is None:
            area = 0.0
        else:
            area = abs(float(trapezoid(component, seconds)))
        center=out.params['p'+str(n)+"_center"].value
        sigma=out.params['p'+str(n)+"_sigma"].value
        amplitude=out.params['p'+str(n)+"_amplitude"].value
        gamma=out.params['p'+str(n)+"_gamma"].value

        areas.append([center,sigma,amplitude, gamma,area])

    return(areas)


def n_expgaus_curves(x,number_peaks,parameters):
    """
    Curves that make up a fitted multi-peak model, without drawing them
    The parameters are fixed once the fit has run, so the fitted curve is just
    the sum of the components. Both the matplotlib output (graph_n_expgaus) and
    the interactive plotly charts in the GUI are built from this, so the two
    can never disagree about what was fitted.
    Inputs:
        x: array
        time axis the components are evaluated on
        number_peaks: int
        number of components in parameters
        parameters: list of lists (center, sigma, amplitude, gamma, area)
    Outputs:
        sig_x: array, the time axis as floats
        best_fit: array, sum of every component on sig_x
        components: dict of component index -> (first, last, curve), where
            first/last slice sig_x for the part the component is drawn on
    """
    sig_x=np.asarray(x, dtype=float)
    comps={}
    best_fit=np.zeros_like(sig_x)
    #on a fast sampling instrument a peak can be narrower than the distance
    #between two points, so every component keeps at least a few samples
    step=float(np.median(np.diff(sig_x))) if sig_x.size>1 else 0.0
    for n in range(0,number_peaks):
        center,sigma=parameters[n][0],parameters[n][1]
        #a component is zero everywhere but near its own peak, so it is only
        #evaluated and drawn around the center. On a trace with hundreds of
        #peaks drawing every component over the whole run made the figure
        #take minutes to render.
        reach=max(10*(abs(sigma)+abs(parameters[n][3])), 3*step)
        first=max(0, int(np.searchsorted(sig_x, center-reach, side='left')))
        last=min(sig_x.size, int(np.searchsorted(sig_x, center+reach, side='right')))
        if last-first<3:
            #the spacing around a peak can be coarser than the rest of the trace
            #(coupled scans), so the nearest samples are taken explicitly
            mid=int(np.clip(np.searchsorted(sig_x, center, side='left'), 0, max(0, sig_x.size-3)))
            first, last = mid, min(sig_x.size, mid+3)
        if last-first<2:
            continue
        comp=bemg(sig_x[first:last], parameters[n][2], center, sigma, parameters[n][3])
        comps[n]=(first, last, comp)
        best_fit[first:last]+=comp
    return sig_x, best_fit, comps


def n_expgaus_apexes(x,number_peaks,parameters):
    """
    Top of each fitted peak: its retention time and the height there.

    The center parameter of an exponentially modified gaussian is the middle
    of its gaussian part, not the maximum of the curve: the skew moves the
    visible top by a good fraction of a peak width. The retention time that
    is read off a chromatogram is that maximum, so it is measured on the
    component curves themselves.
    Outputs: list of (retention time, height), one per peak, in peak order
    """
    sig_x,_best_fit,comps=n_expgaus_curves(x,number_peaks,parameters)
    tops=[]
    for n in range(0,number_peaks):
        if n not in comps:
            #no room around the peak to draw it; report the fitted center
            tops.append((float(parameters[n][0]), 0.0))
            continue
        first,_last,comp=comps[n]
        i=int(np.argmax(comp))
        tops.append((float(sig_x[first+i]), float(comp[i])))
    return tops


def graph_n_expgaus(x,y,number_peaks,parameters,name,ax=None,add_text=1,raw_y=None,title=None):
    """
    Combines multiple exponential gaussian fits together to create graph output
    Inputs:
        x, y: array
        time and variable series respectively
        number_peaks: int
        number of peaks in the sample
        parameters: list of lists containing the parameters for each exponential gaussian
        name: name of the image file for graphical output
        title: text to put above the graph (and in the saved image)

    Prints: 
        Summary graphs Final Fit+ individual chromatographs 
    Returns: 
        Nothing
    """

 

    if number_peaks<=0:
        return
    #the parameters are fixed, so the fitted curve is just the sum of the
    #components. Building an lmfit model of every peak over the whole trace and
    #"fitting" it reevaluated each component many times, which took minutes on
    #a trace with hundreds of peaks; numpy evaluates each component once.
    sig_x, best_fit, comps = n_expgaus_curves(x, number_peaks, parameters)

    if ax is None:
        fig, ax = plt.subplots(1, 1, figsize=(20, 10))
    #plots the acquired chromatogram behind the fitted signal
    if raw_y is not None and len(raw_y) == len(x):
        ax.plot(sig_x, np.asarray(raw_y), color='0.65', linewidth=1, label='Raw chromatogram')
    #plots the signal the fit was made on
    ax.plot(sig_x, y, color='tab:orange', linewidth=1, label='Signal (denoised)')
    #the fit is drawn over the signal it fits, so a peak that is not matched
    #shows up as orange instead of disappearing behind the fitted curve
    ax.plot(sig_x, best_fit, '-', color='tab:blue', linewidth=1.4, label='best fit', zorder=3)

    #plots each peak
    legend_peak=min(comps) if comps else None
    for n in sorted(comps):
        first,last,comp=comps[n]
        #one legend entry stands for all the components; the centers are printed on the graph
        component_label='Peak component' if n==legend_peak else '_nolegend_'
        ax.plot(sig_x[first:last], comp, '--', label=component_label)
        ax.fill_between(sig_x[first:last], comp.min(), comp, alpha=0.5)
        #adds peak location on the actual output graph
        if add_text==1:
            center=parameters[n][0]
            ax.text(center, parameters[n][2]+1, str(center)[0:5], fontsize=8,horizontalalignment='center')
    ax.legend(loc='best')
    if title is not None:
        #set before saving so the image carries the same title as the screen
        ax.set_title(title)

    # sample names can carry characters Windows does not allow in file names
    safe_name=re.sub(r'[\\/:*?"<>|]', '_', str(name))
    ax.figure.savefig(safe_name+".png")


def find_locations_peaks(x,y,peak_prominence_cutoff,height_cutoff,graph=False,ax=None,raw_y=None):
    """
    

    Parameters
    ----------
    x : List of floats 
        Time axis 
    y : List of floats 
        Signal axis
    peak_prominence_cutoff : float
        Value at which to cut off prominence. Prominences below this value are not accepted as real peaks 
    height_cutoff : float 
        Value at which to cut off peak height. Heights below this value are not accepted as real peaks 
    graph : Bool, optional
        Whether to graph peak locations or not . The default is False.
    raw_y : array, optional
        Untransformed signal on the same time axis. When given, it is drawn
        behind the denoised trace so the detected peaks can be checked
        against the chromatogram as acquired. The default is None.

    Returns
    -------
    time: list of floats 
    list of peak times 
    
    heights: list of floats 
    list of peak heights (index is the same as time )
    """
    
    #Finds time averaged derivative
    data=pd.DataFrame()
    data["Time"]=x
    data["Value"]=y
    if graph:
        if ax is None:

            fig,ax=plt.subplots(1,1,figsize=(10,10))
        else:
            ax=ax
        #plots the acquired chromatogram behind the processed signal
        if raw_y is not None and len(raw_y) == len(data):
            sns.lineplot(x=data['Time'], y=np.asarray(raw_y), label='Raw chromatogram',
                         color='0.65', linewidth=1, ax=ax)
        sns.lineplot(x=data['Time'], y=data['Value'], label='Signal (denoised)',ax=ax)

    # keep the peaks that pass both the prominence and height thresholds
    peaks = find_peaks(data['Value'],prominence=peak_prominence_cutoff,height=height_cutoff)[0]
    #plots IDed peaks on the underlying data 
    if graph:
        sns.scatterplot(x=data["Time"].values[peaks], y=data["Value"].values[peaks], s = 55,
                 label = 'Peak Centers',ax=ax)
        #plt.show()
       
    times=data["Time"].values[peaks]
    heights=data["Value"].values[peaks]
        
    
    

    #converts reference peaks into the time domain (rather than index )
    return times,heights
def find_peak_windows(x,y,reference_peak_list,heights,start,end,margin=None):
    """


    Parameters
    ----------
    x : List of floats
        TIME SERIES
    y : List of floats
        VALUE SERIES
    reference_peak_list : list of floats
        List of peak locations
    heights : list of floats
        List of peak heights
    start : int or float
        Start time of series
    end : int or float
       End time of series
    margin : float, optional
        Distance, in x units, kept on either side of the outermost peak of a
        window. Keeping the fitted span close to the peaks matters for narrow
        peaks: the exponential gaussian is written with an exponential of
        1/gamma, and over a long stretch of baseline that term overflows and
        the fit fails. The default is None, which keeps the old bounds.

    Returns
    -------
    windows : list of three variables for each window
        Locations: all peaks in window
        Heights: heights of all peaks in window
        Bounds: start and end location of window. Windows never overlap: ones
        that grew into each other are merged, so no stretch of the trace is
        fitted twice

    """
    x=list(x)
    y=list(y)
    windows=[]
    indices=[start]
    #finds all zeroes in graph
    zc_idxs = np.where(np.diff(np.sign(y)))[0]+1 # indices of element before zero crossing
    for k in zc_idxs:
        indices.append(x[k])
    current_window=[]
    current_height=[]
    current_loc=[]
    current_index=0
    indices.append(end)
    #starts lower bound at current index 
    bounds=[indices[current_index]]
    #iterates through all peaks and heights 
    for loc,height in zip(reference_peak_list,heights):
        inwindow=False
        while inwindow==False:
            #add peak to current window
            if loc<indices[current_index] or current_index>=len(indices)-1:
                current_loc.append(loc)
                current_height.append(height)
                inwindow=True
           #once you're beyond index end of the window, break window
            else:
                current_index+=1
                if current_loc!=[]:
                    bounds.append(indices[current_index])
                    current_window=[current_loc,current_height,bounds]
                    windows.append(current_window)
                    current_window=[]
                    current_height=[]
                    current_loc=[]
                    bounds=[indices[current_index]]
    #end final window
    bounds.append(end)
    current_window=[current_loc,current_height,bounds]
    windows.append(current_window)

    #A window cut at the zero crossings can be narrower than the peaks inside it:
    #on a fast sampling instrument a peak spans one or two points, and the
    #exponential gaussian fit needs four parameters per peak, so a window that
    #short makes the fit fail and the peak never reaches the results table.
    #Widen only the windows that are too small; the others are left untouched.
    signal=np.asarray(x, dtype=float)
    for window in windows:
        if window[0]==[] or signal.size<2:
            continue
        if margin is not None:
            #keep the fitted span around the peaks instead of dragging in
            #minutes of baseline that the peak model cannot describe
            clip_low=max(window[2][0], min(window[0])-margin)
            clip_high=min(window[2][1], max(window[0])+margin)
            if clip_high>clip_low:
                window[2][0], window[2][1] = clip_low, clip_high
        low, high = window[2][0], window[2][1]
        first=int(np.searchsorted(signal, low, side='left'))
        last=int(np.searchsorted(signal, high, side='left'))
        needed=4*len(window[0])+2
        if last-first>=needed:
            continue
        pad=(needed-(last-first)+1)//2
        first=max(0, first-pad)
        last=min(signal.size, last+pad)
        first=max(0, min(first, last-needed))
        last=min(signal.size, max(last, first+needed))
        window[2][0]=signal[first]
        #fit_peaks keeps points below the upper bound, so it has to clear the last sample
        if last<signal.size:
            window[2][1]=signal[last]
        else:
            window[2][1]=signal[-1]+(signal[-1]-signal[-2])

    #On a crowded part of the trace the zero crossings come only a sample or two
    #apart, so widening each of those windows makes them overlap and the same
    #points get fitted twice: the summed fit then rises far above the signal.
    #Overlapping windows are merged and their peaks fitted together instead.
    merged=[]
    for window in windows:
        if not window[0]:
            continue
        if merged and window[2][0]<merged[-1][2][1]:
            target=merged[-1]
            target[0]+=window[0]
            target[1]+=window[1]
            target[2][0]=min(target[2][0], window[2][0])
            target[2][1]=max(target[2][1], window[2][1])
        else:
            merged.append([window[0], window[1], window[2]])

    #a merged window can still be too short for its peaks; it grows only into
    #the gap to its neighbours so the windows never overlap again
    for i, window in enumerate(merged):
        first=int(np.searchsorted(signal, window[2][0], side='left'))
        last=int(np.searchsorted(signal, window[2][1], side='left'))
        needed=4*len(window[0])+2
        if last-first>=needed:
            continue
        room_low=0 if i==0 else int(np.searchsorted(signal, merged[i-1][2][1], side='left'))
        room_high=signal.size if i==len(merged)-1 else int(np.searchsorted(signal, merged[i+1][2][0], side='left'))
        pad=(needed-(last-first)+1)//2
        first=max(room_low, first-pad)
        last=min(room_high, last+pad)
        first=max(room_low, min(first, last-needed))
        last=min(room_high, max(last, first+needed))
        if last-first<2:
            continue
        window[2][0]=signal[first]
        window[2][1]=signal[last] if last<signal.size else signal[-1]+(signal[-1]-signal[-2])

    return merged
def find_peak_areas(single_rep,start,end,name="graph",canonical_peaks=None,graph=False,prominence_cutoff=0.05,height_cutoff=1,gamma_min=1,gamma_max=5,gamma_center=2,peak_variation=0.1,
                    sigma_min=0.05,sigma_max=0.2,sigma_center=0.1,height_scale=0.2,height_scale_high=1,ax=None):
    """
    

    Parameters
    ----------
    single_rep : pandas dataframe
        dataframe containing only time/value information of the replicate of interest 
    start : int or float
        start time of the region of interest 
    end : int or float
        end time of the region of interest
    canonical_peaks : list of floats, optional
        List of canonical peaks (on the time axis). The default is None.
    graph : BOOL, optional
        Whether or not to graph outputs. The default is False.
    prominence_cutoff: float
        minimum prominence to define a single peak 
    height_cutoff: flaot 
        mimimum height to define a single peak 
    gamma_min: float: 
        mimimum value of gamma for exponential gaussian fit (see lmfit documentation)
    gamma_max: float: 
        maximum value of gamma for exponential gaussian fit (see lmfit documentation)
    gamma_center: float: 
        initial guess of value of gamma for exponential gaussian fit (see lmfit documentation)
    peak_variation: float 
        max variation of center for exponential gaussian fits 
    sigma_min: float 
        min sigma for exponential gaussian fits 
    sigma_max: float 
        max sigma for exponential gaussian fits 
    sigma_center: float 
        guess for sigma for exponential gaussian fits 
    height_scale: float 
        minimum amplitude for exponential gaussian fits 
    height_scale_high: float 
        maximum amplitude for exponential gaussian fits 
    name: string
        name of fileoutput for graph

    Returns
    -------
    locs : list of floats 
        Peak locations 
    f_areas : list of floats 
        Peak areas, matched to peak locations by index 

    """
    #makes time axis 
    x=single_rep.loc[(single_rep['Time']>=start) & (single_rep['Time']<=end)]['Time']
    #makes value axis 
    y=single_rep.loc[(single_rep['Time']>=start) & (single_rep['Time']<=end)]['Value']
    #denoises y-axis 
    #y=remove_noise(y)
    

    # if there are no input peaks, find peaks 
    if canonical_peaks is None:
        reference_peak_list,heights=find_locations_peaks(x,y,prominence_cutoff,height_cutoff,graph=graph)
    #else just use canonical peaks 
    else:
        reference_peak_list=canonical_peaks
   
    areas=[]
    #find peak windows to improve runtime 
    windows=find_peak_windows(x,y,reference_peak_list,heights,start,end)
    df=pd.DataFrame()
    df['Time']=single_rep.loc[(single_rep['Time']>=start) & (single_rep['Time']<=end)]['Time']
    df['y']=single_rep.loc[(single_rep['Time']>=start) & (single_rep['Time']<=end)]['Value']
    df['denoised_y']=remove_noise(y)

    #goes through each window and finds area for each
    for window in windows:
        locs=window[0]
        heights=window[1]
        bounds=window[2]
        sub_x=df.loc[(df['Time']>=bounds[0]) & (df['Time']<bounds[1])]['Time']
        sub_y=df.loc[(df['Time']>=bounds[0]) & (df['Time']<bounds[1])]['y']
        area=model_n_expgaus(sub_x,sub_y,len(locs),locs,heights,gamma_min,gamma_max,gamma_center,peak_variation,sigma_min,sigma_max,sigma_center,height_scale,height_scale_high)
        #a window that cannot be fitted returns None; skip it instead of failing
        if area:
            areas+=area
    #graphs if required 
    if graph:
        graph_n_expgaus(x,y,len(areas),areas,name,ax=ax)
    locs=[]
    f_areas=[]
    for peak in areas:
        locs.append(peak[0])
        f_areas.append(peak[4])
    return locs,f_areas


