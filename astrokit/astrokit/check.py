"""Input validation shared by the modules. Errors are ValueError with a
message that says what was wrong, so a strategic agent can log and react."""
import math


def finite(x, name):
    try:
        xf = float(x)
    except (TypeError, ValueError):
        raise ValueError("%s must be a number, got %r" % (name, x))
    if not math.isfinite(xf):
        raise ValueError("%s must be finite, got %r" % (name, x))
    return xf


def positive(x, name):
    xf = finite(x, name)
    if xf <= 0.0:
        raise ValueError("%s must be > 0, got %r" % (name, x))
    return xf


def vec3(v, name, nonzero=False):
    try:
        n = len(v)
    except TypeError:
        raise ValueError("%s must be a 3-vector, got %r" % (name, v))
    if n != 3:
        raise ValueError("%s must have 3 components, got %d" % (name, n))
    out = (finite(v[0], name + "[0]"), finite(v[1], name + "[1]"),
           finite(v[2], name + "[2]"))
    if nonzero and out[0] == 0.0 and out[1] == 0.0 and out[2] == 0.0:
        raise ValueError("%s must not be the zero vector" % name)
    return out
